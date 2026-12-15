"""Atomic per-session persistence for committed watch checkpoints."""

import dataclasses
import datetime
import enum
import json
import logging
import pathlib
import urllib.parse
from collections.abc import Sequence
from typing import Annotated, Any

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    ValidationError,
)

from .models import (
    DEFAULT_GITHUB_HOST,
    CheckState,
    Mergeability,
    MergeState,
    PullRequestRef,
    PullRequestSnapshot,
    PullRequestStatus,
    WakeTrigger,
    WatchCursors,
    WatchPolicy,
    WatchState,
    coerce_enum,
    format_utc_iso,
    normalize_reviewers,
    parse_utc_iso,
    validate_github_host,
    validate_session_id,
)
from .wake import write_text_atomic

__all__ = [
    "STATE_VERSION",
    "SavedSession",
    "load_session",
    "save_session",
    "state_file",
]

STATE_VERSION = 1

logger = logging.getLogger("ghark")


@dataclasses.dataclass(frozen=True, slots=True)
class SavedSession:
    watches: tuple[WatchState, ...] = ()
    reviewers: frozenset[str] = frozenset()


def state_file(state_dir: pathlib.Path, session: str) -> pathlib.Path:
    """Path to ``session``'s persisted state file inside ``state_dir``."""
    return state_dir / f"{validate_session_id(session)}.state.json"


def save_session(
    state_dir: pathlib.Path,
    session: str,
    watches: Sequence[WatchState],
    reviewers: frozenset[str],
    *,
    host: str = DEFAULT_GITHUB_HOST,
) -> None:
    """Atomically write committed watches and reviewers for ``session``."""
    normalized_host = validate_github_host(host)
    path = state_file(state_dir, session)
    unique: dict[PullRequestRef, WatchState] = {}
    for watch in watches:
        unique.setdefault(watch.pr, watch)
    ordered = sorted(unique.values(), key=lambda watch: watch.pr.sort_key)
    payload = {
        "version": STATE_VERSION,
        "host": normalized_host,
        "reviewers": sorted(normalize_reviewers(reviewers)),
        "watches": [_watch_to_disk(watch) for watch in ordered],
    }
    write_text_atomic(path, json.dumps(payload, indent=2) + "\n")


def load_session(
    state_dir: pathlib.Path,
    session: str,
    *,
    host: str = DEFAULT_GITHUB_HOST,
) -> SavedSession | None:
    """Load persisted watches and reviewers for ``session``, or ``None``."""
    expected_host = validate_github_host(host)
    path = state_file(state_dir, session)
    envelope = _read_envelope(path, session)
    if envelope is None:
        return None
    if envelope.host != expected_host:
        logger.warning(
            "Ignoring state file %s for session %s: saved for host %s, expected %s.",
            path,
            session,
            envelope.host,
            expected_host,
        )
        return None
    reviewers = _load_reviewers(envelope.reviewers, path, session)
    watches = _load_watches(envelope.watches, path, session, host=expected_host)
    if envelope.watches and not watches:
        logger.warning(
            "Ignoring state file %s for session %s: all watch entries were malformed.",
            path,
            session,
        )
        return None
    return SavedSession(watches=watches, reviewers=reviewers)


# --- Serialization & schema validation ----------------------------------------


def _watch_to_disk(watch: WatchState) -> dict[str, Any]:
    cursors = watch.cursors
    policy = watch.policy
    return {
        "pr": dataclasses.asdict(watch.pr),
        "snapshot": dataclasses.asdict(watch.snapshot),
        "timeline_cursor": cursors.timeline,
        "review_cursor": format_utc_iso(cursors.review),
        "subscribed_at": format_utc_iso(cursors.subscribed_at),
        "seen_comment_ids": sorted(cursors.seen_comment_ids),
        "pending_review_ids": sorted(cursors.pending_review_ids),
        "updated_at": cursors.updated_at,
        "wake_on": sorted(policy.wake_on) if policy.wake_on is not None else None,
        "reviewers": sorted(policy.reviewers) if policy.reviewers is not None else None,
        "woken_ci_failure_oid": watch.woken_ci_failure_oid,
        "woken_conflict_oid": watch.woken_conflict_oid,
        "reported_failed_checks": sorted(watch.reported_failed_checks),
        "has_pending_checks": watch.has_pending_checks,
        "seen_comment_edits": [
            [comment_id, format_utc_iso(edited_at)]
            for comment_id, edited_at in sorted(cursors.seen_comment_edits)
        ],
    }


def _enum_validator[E: enum.StrEnum](enum_type: type[E], default: E) -> BeforeValidator:
    return BeforeValidator(lambda v: coerce_enum(enum_type, v, default))


_PrStatusField = Annotated[
    PullRequestStatus, _enum_validator(PullRequestStatus, PullRequestStatus.UNKNOWN)
]
_MergeabilityField = Annotated[
    Mergeability, _enum_validator(Mergeability, Mergeability.UNKNOWN)
]
_MergeStateField = Annotated[
    MergeState, _enum_validator(MergeState, MergeState.UNKNOWN)
]
_CheckStateField = Annotated[
    CheckState, _enum_validator(CheckState, CheckState.UNKNOWN)
]
_PositiveInt = Annotated[StrictInt, Field(ge=1)]
_UtcIso = Annotated[datetime.datetime, BeforeValidator(parse_utc_iso)]
_Host = Annotated[StrictStr, AfterValidator(validate_github_host)]


class _Schema(BaseModel):
    model_config = ConfigDict(extra="ignore")


class _PrSchema(_Schema):
    owner: StrictStr
    repo: StrictStr
    number: _PositiveInt


class _SnapshotSchema(_Schema):
    status: _PrStatusField = PullRequestStatus.UNKNOWN
    mergeable: _MergeabilityField = Mergeability.UNKNOWN
    merge_state: _MergeStateField = MergeState.UNKNOWN
    head_oid: StrictStr = ""
    checks: _CheckStateField = CheckState.UNKNOWN
    title: StrictStr = ""
    url: StrictStr = ""


class _WatchSchema(_Schema):
    pr: _PrSchema
    snapshot: _SnapshotSchema
    timeline_cursor: StrictStr | None = None
    review_cursor: _UtcIso
    subscribed_at: _UtcIso
    seen_comment_ids: list[_PositiveInt] = Field(default_factory=list)
    pending_review_ids: list[_PositiveInt] = Field(default_factory=list)
    updated_at: StrictStr = ""
    wake_on: list[StrictStr] | None = None
    reviewers: list[StrictStr] | None = None
    woken_ci_failure_oid: StrictStr = ""
    woken_conflict_oid: StrictStr = ""
    reported_failed_checks: list[StrictStr] = Field(default_factory=list)
    has_pending_checks: bool = False
    seen_comment_edits: list[tuple[_PositiveInt, _UtcIso]] = Field(default_factory=list)

    def to_watch(self) -> WatchState:
        return WatchState(
            pr=PullRequestRef(**self.pr.model_dump()),
            snapshot=PullRequestSnapshot(**self.snapshot.model_dump()),
            cursors=WatchCursors(
                timeline=self.timeline_cursor or None,
                review=self.review_cursor,
                subscribed_at=self.subscribed_at,
                updated_at=self.updated_at,
                seen_comment_ids=frozenset(self.seen_comment_ids),
                pending_review_ids=frozenset(self.pending_review_ids),
                seen_comment_edits=frozenset(self.seen_comment_edits),
            ),
            policy=WatchPolicy(
                wake_on=_parse_saved_wake_on(self.wake_on),
                reviewers=(
                    frozenset(self.reviewers) if self.reviewers is not None else None
                ),
            ),
            woken_ci_failure_oid=self.woken_ci_failure_oid,
            woken_conflict_oid=self.woken_conflict_oid,
            reported_failed_checks=frozenset(self.reported_failed_checks),
            has_pending_checks=self.has_pending_checks,
        )


def _parse_saved_wake_on(raw: list[str] | None) -> frozenset[WakeTrigger] | None:
    if raw is None:
        return None
    triggers: list[WakeTrigger] = []
    for item in raw:
        try:
            triggers.append(WakeTrigger(item))
        except ValueError:
            logger.warning("Ignoring unknown saved wake trigger %r.", item)
    return frozenset(triggers)


class _SessionEnvelope(_Schema):
    version: Annotated[StrictInt, Field(ge=STATE_VERSION, le=STATE_VERSION)]
    host: _Host = DEFAULT_GITHUB_HOST
    reviewers: Any = Field(default_factory=list)
    watches: list[Any] = Field(default_factory=list)


def _read_envelope(path: pathlib.Path, session: str) -> _SessionEnvelope | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning(
            "Could not read state file %s for session %s: %s", path, session, exc
        )
        return None
    try:
        return _SessionEnvelope.model_validate_json(raw)
    except ValidationError as exc:
        detail = _format_validation_error(exc)
        logger.warning(
            "Ignoring state file %s for session %s: %s", path, session, detail
        )
        return None


def _load_reviewers(raw: Any, path: pathlib.Path, session: str) -> frozenset[str]:
    if isinstance(raw, list):
        return normalize_reviewers(v for v in raw if isinstance(v, str))
    logger.warning("Ignoring malformed reviewers in %s for session %s.", path, session)
    return frozenset()


def _load_watches(
    entries: Sequence[Any],
    path: pathlib.Path,
    session: str,
    *,
    host: str,
) -> tuple[WatchState, ...]:
    watches: list[WatchState] = []
    seen: set[PullRequestRef] = set()
    for entry in entries:
        watch = _parse_watch_entry(entry, path, session, host=host)
        if watch is None:
            continue
        if watch.pr in seen:
            logger.warning(
                "Skipping duplicate watch entry %s in %s for session %s.",
                watch.pr,
                path,
                session,
            )
            continue
        seen.add(watch.pr)
        watches.append(watch)
    return tuple(watches)


def _parse_watch_entry(
    entry: Any,
    path: pathlib.Path,
    session: str,
    *,
    host: str,
) -> WatchState | None:
    try:
        watch = _WatchSchema.model_validate(entry).to_watch()
    except (ValidationError, ValueError) as exc:
        detail = (
            _format_validation_error(exc)
            if isinstance(exc, ValidationError)
            else str(exc)
        )
        logger.warning(
            "Skipping malformed watch entry in %s for session %s: %s",
            path,
            session,
            detail,
        )
        return None
    if not _snapshot_url_matches_host(watch.snapshot.url, host):
        logger.warning(
            "Skipping watch %s in %s for session %s: "
            "snapshot URL %r does not match host %s.",
            watch.pr,
            path,
            session,
            watch.snapshot.url,
            host,
        )
        return None
    return watch


def _snapshot_url_matches_host(url: str, expected_host: str) -> bool:
    if not url:
        return True
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    return (
        parsed.scheme.lower() in {"http", "https"}
        and parsed.netloc.lower() == expected_host
    )


def _format_validation_error(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors(include_url=False, include_input=False):
        loc = ".".join(str(part) for part in err["loc"])
        parts.append(f"{loc}: {err['msg']}" if loc else err["msg"])
    return "; ".join(parts)
