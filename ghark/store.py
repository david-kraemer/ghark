"""Atomic per-session persistence for committed watch checkpoints."""

import contextlib
import dataclasses
import datetime
import logging
import os
import pathlib
import tempfile
from collections.abc import Iterable, Sequence
from typing import Annotated, Any, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from .models import (
    CheckState,
    Mergeability,
    MergeState,
    PullRequestRef,
    PullRequestSnapshot,
    PullRequestStatus,
    WatchState,
    validate_session_id,
)

__all__ = [
    "STATE_VERSION",
    "SavedSession",
    "load_session",
    "save_session",
    "state_file",
]

STATE_VERSION = 1

_PositiveInt = Annotated[StrictInt, Field(ge=1)]

logger = logging.getLogger("ghark")


@dataclasses.dataclass(frozen=True, slots=True)
class SavedSession:
    watches: tuple[WatchState, ...] = ()
    reviewers: frozenset[str] = frozenset()


class _Schema(BaseModel):
    model_config = ConfigDict(extra="ignore")


class _PullRequestSchema(_Schema):
    owner: StrictStr
    repo: StrictStr
    number: _PositiveInt


class _SnapshotSchema(_Schema):
    status: PullRequestStatus = PullRequestStatus.UNKNOWN
    mergeable: Mergeability = Mergeability.UNKNOWN
    merge_state: MergeState = MergeState.UNKNOWN
    head_oid: StrictStr = ""
    checks: CheckState = CheckState.UNKNOWN
    title: StrictStr = ""
    url: StrictStr = ""

    @field_validator("status", "mergeable", "merge_state", "checks", mode="before")
    @classmethod
    def _coerce_enum(cls, value: Any, info: ValidationInfo) -> Any:
        if info.field_name is None:
            raise ValueError("Missing field name for enum coercion.")
        default = cls.model_fields[info.field_name].default
        enum_type = type(default)
        if isinstance(value, enum_type):
            return value
        if isinstance(value, str):
            with contextlib.suppress(ValueError):
                return enum_type(value)
        return default


class _WatchSchema(_Schema):
    pr: _PullRequestSchema
    snapshot: _SnapshotSchema
    timeline_cursor: StrictStr | None = None
    review_cursor: AwareDatetime
    subscribed_at: AwareDatetime
    seen_comment_ids: list[_PositiveInt] = Field(default_factory=list)
    pending_review_ids: list[_PositiveInt] = Field(default_factory=list)
    updated_at: StrictStr = ""

    @field_validator("timeline_cursor", mode="after")
    @classmethod
    def _normalize_timeline_cursor(cls, value: str | None) -> str | None:
        return value or None

    @field_validator("review_cursor", "subscribed_at", mode="before")
    @classmethod
    def _require_iso_string(cls, value: Any) -> datetime.datetime:
        if isinstance(value, datetime.datetime):
            return value
        if not isinstance(value, str) or not value:
            raise ValueError("Timestamp must be an ISO 8601 string.")
        return datetime.datetime.fromisoformat(value)

    @field_validator("review_cursor", "subscribed_at", mode="after")
    @classmethod
    def _normalize_utc(cls, value: datetime.datetime) -> datetime.datetime:
        try:
            return value.astimezone(datetime.UTC)
        except OverflowError as exc:
            raise ValueError("Timestamp is out of UTC range.") from exc

    @model_validator(mode="after")
    def _check_cursor_order(self) -> Self:
        if self.review_cursor < self.subscribed_at:
            raise ValueError("Review cursor cannot predate the subscription.")
        return self

    def to_watch(self) -> WatchState:
        return WatchState(
            pr=PullRequestRef(self.pr.owner, self.pr.repo, self.pr.number),
            snapshot=PullRequestSnapshot(
                status=self.snapshot.status,
                mergeable=self.snapshot.mergeable,
                merge_state=self.snapshot.merge_state,
                head_oid=self.snapshot.head_oid,
                checks=self.snapshot.checks,
                title=self.snapshot.title,
                url=self.snapshot.url,
            ),
            timeline_cursor=self.timeline_cursor,
            review_cursor=self.review_cursor,
            subscribed_at=self.subscribed_at,
            seen_comment_ids=frozenset(self.seen_comment_ids),
            pending_review_ids=frozenset(self.pending_review_ids),
            updated_at=self.updated_at,
        )

    @classmethod
    def from_watch(cls, watch: WatchState) -> Self:
        return cls(
            pr=_PullRequestSchema.model_validate(watch.pr, from_attributes=True),
            snapshot=_SnapshotSchema.model_validate(
                watch.snapshot, from_attributes=True
            ),
            timeline_cursor=watch.timeline_cursor,
            review_cursor=watch.review_cursor,
            subscribed_at=watch.subscribed_at,
            seen_comment_ids=sorted(watch.seen_comment_ids),
            pending_review_ids=sorted(watch.pending_review_ids),
            updated_at=watch.updated_at,
        )


class _SessionEnvelope(_Schema):
    version: StrictInt
    reviewers: Any = Field(default_factory=list)
    watches: list[Any] = Field(default_factory=list)

    @field_validator("version")
    @classmethod
    def _check_version(cls, value: int) -> int:
        if value != STATE_VERSION:
            raise ValueError(f"unsupported version {value!r}")
        return value


class _SavedSessionSchema(_Schema):
    version: StrictInt
    reviewers: list[StrictStr]
    watches: list[_WatchSchema]


def _normalize_reviewers(values: Iterable[Any]) -> frozenset[str]:
    return frozenset(
        value.strip().lower()
        for value in values
        if isinstance(value, str) and value.strip()
    )


def _format_validation_error(exc: ValidationError) -> str:
    parts: list[str] = []
    for err in exc.errors(include_url=False, include_input=False):
        loc = ".".join(str(part) for part in err["loc"])
        msg = err["msg"]
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts)


def _watch_sort_key(watch: WatchState) -> tuple[str, str, int]:
    return (watch.pr.owner.lower(), watch.pr.repo.lower(), watch.pr.number)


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
        logger.warning(
            "Ignoring state file %s for session %s: %s",
            path,
            session,
            _format_validation_error(exc),
        )
        return None


def _load_reviewers(raw: Any, path: pathlib.Path, session: str) -> frozenset[str]:
    if isinstance(raw, list):
        return _normalize_reviewers(raw)
    logger.warning("Ignoring malformed reviewers in %s for session %s.", path, session)
    return frozenset()


def _load_watches(
    entries: Sequence[Any], path: pathlib.Path, session: str
) -> tuple[WatchState, ...]:
    watches: list[WatchState] = []
    seen_prs: set[PullRequestRef] = set()
    for entry in entries:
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
            continue
        if watch.pr in seen_prs:
            logger.warning(
                "Skipping duplicate watch entry %s in %s for session %s.",
                watch.pr,
                path,
                session,
            )
            continue
        seen_prs.add(watch.pr)
        watches.append(watch)
    return tuple(watches)


def _write_atomic(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staging_path: pathlib.Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as staging:
            staging_path = pathlib.Path(staging.name)
            staging.write(content)
        os.replace(staging_path, path)
    finally:
        if staging_path is not None:
            with contextlib.suppress(OSError):
                staging_path.unlink(missing_ok=True)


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
    unique_watches: dict[PullRequestRef, WatchState] = {}
    for watch in watches:
        unique_watches.setdefault(watch.pr, watch)
    payload = _SavedSessionSchema(
        version=STATE_VERSION,
        reviewers=sorted(_normalize_reviewers(reviewers)),
        watches=[
            _WatchSchema.from_watch(watch)
            for watch in sorted(unique_watches.values(), key=_watch_sort_key)
        ],
    )
    _write_atomic(path, payload.model_dump_json(indent=2) + "\n")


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
