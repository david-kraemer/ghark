"""Atomic per-session persistence for committed watch checkpoints."""

import dataclasses
import datetime
import json
import logging
import pathlib
from collections.abc import Sequence
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    ValidationError,
)

from .models import (
    CheckState,
    Mergeability,
    MergeState,
    PullRequestRef,
    PullRequestSnapshot,
    PullRequestStatus,
    WakeTrigger,
    WatchState,
    coerce_enum,
    normalize_reviewers,
    parse_utc_iso,
    validate_session_id,
)
from .wake import write_text_atomic

__all__ = [
    "STATE_VERSION",
    "SavedSession",
    "format_validation_error",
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
) -> None:
    """Atomically write committed watches and reviewers for ``session``."""
    path = state_file(state_dir, session)
    unique: dict[PullRequestRef, WatchState] = {}
    for watch in watches:
        unique.setdefault(watch.pr, watch)
    ordered = sorted(unique.values(), key=lambda watch: watch.pr.sort_key)
    payload = {
        "version": STATE_VERSION,
        "reviewers": sorted(normalize_reviewers(reviewers)),
        "watches": [dataclasses.asdict(watch) for watch in ordered],
    }
    write_text_atomic(path, json.dumps(payload, indent=2, default=_json_default) + "\n")


def load_session(state_dir: pathlib.Path, session: str) -> SavedSession | None:
    """Load persisted watches and reviewers for ``session``, or ``None``."""
    path = state_file(state_dir, session)
    envelope = _read_envelope(path, session)
    if envelope is None:
        return None
    reviewers = _load_reviewers(envelope.reviewers, path, session)
    watches = _load_watches(envelope.watches, path, session)
    if envelope.watches and not watches:
        logger.warning(
            "Ignoring state file %s for session %s: all watch entries were malformed.",
            path,
            session,
        )
        return None
    return SavedSession(watches=watches, reviewers=reviewers)


# --- Serialization & schema validation ----------------------------------------


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime.datetime):
        return value.astimezone(datetime.UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, frozenset):
        return sorted(value)
    raise TypeError(f"Unsupported type: {type(value).__name__}")


def _enum_field(enum_type: Any, default: Any) -> Any:
    validator = BeforeValidator(lambda v: coerce_enum(enum_type, v, default))
    return Annotated[enum_type, validator, Field(default=default)]


_PositiveInt = Annotated[StrictInt, Field(ge=1)]
_NonEmptyStr = Annotated[StrictStr, Field(min_length=1)]
_UtcIso = Annotated[datetime.datetime, BeforeValidator(parse_utc_iso)]


class _Schema(BaseModel):
    model_config = ConfigDict(extra="ignore")


class _PrSchema(_Schema):
    owner: StrictStr
    repo: StrictStr
    number: _PositiveInt


class _SnapshotSchema(_Schema):
    status: _enum_field(PullRequestStatus, PullRequestStatus.UNKNOWN)
    mergeable: _enum_field(Mergeability, Mergeability.UNKNOWN)
    merge_state: _enum_field(MergeState, MergeState.UNKNOWN)
    head_oid: StrictStr = ""
    checks: _enum_field(CheckState, CheckState.UNKNOWN)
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
    seen_comment_edits: list[tuple[_PositiveInt, _NonEmptyStr]] = Field(
        default_factory=list
    )

    def to_watch(self) -> WatchState:
        return WatchState(
            pr=PullRequestRef(**self.pr.model_dump()),
            snapshot=PullRequestSnapshot(**self.snapshot.model_dump()),
            timeline_cursor=self.timeline_cursor or None,
            review_cursor=self.review_cursor,
            subscribed_at=self.subscribed_at,
            seen_comment_ids=frozenset(self.seen_comment_ids),
            pending_review_ids=frozenset(self.pending_review_ids),
            updated_at=self.updated_at,
            wake_on=_parse_saved_wake_on(self.wake_on),
            reviewers=frozenset(self.reviewers) if self.reviewers is not None else None,
            woken_ci_failure_oid=self.woken_ci_failure_oid,
            woken_conflict_oid=self.woken_conflict_oid,
            seen_comment_edits=frozenset(self.seen_comment_edits),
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
        detail = format_validation_error(exc)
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
    entries: Sequence[Any], path: pathlib.Path, session: str
) -> tuple[WatchState, ...]:
    watches: list[WatchState] = []
    seen: set[PullRequestRef] = set()
    for entry in entries:
        try:
            watch = _WatchSchema.model_validate(entry).to_watch()
        except (ValidationError, ValueError) as exc:
            detail = (
                format_validation_error(exc)
                if isinstance(exc, ValidationError)
                else str(exc)
            )
            logger.warning(
                "Skipping malformed watch entry in %s for session %s: %s",
                path,
                session,
                detail,
            )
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


def format_validation_error(exc: ValidationError) -> str:
    """Format a Pydantic ``ValidationError`` into a concise semicolon-separated line."""
    parts = []
    for err in exc.errors(include_url=False, include_input=False):
        loc = ".".join(str(part) for part in err["loc"])
        parts.append(f"{loc}: {err['msg']}" if loc else err["msg"])
    return "; ".join(parts)
