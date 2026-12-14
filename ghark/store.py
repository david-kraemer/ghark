"""Atomic per-session persistence for committed watch checkpoints."""

import contextlib
import dataclasses
import datetime
import enum
import json
import logging
import os
import pathlib
import tempfile
from collections.abc import Sequence
from typing import Any, TypeVar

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

_EnumT = TypeVar("_EnumT", bound=enum.StrEnum)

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
    unique_watches: dict[PullRequestRef, WatchState] = {}
    for watch in watches:
        unique_watches.setdefault(watch.pr, watch)
    payload = {
        "version": STATE_VERSION,
        "reviewers": sorted(
            {
                reviewer.strip().lower()
                for reviewer in reviewers
                if isinstance(reviewer, str) and reviewer.strip()
            }
        ),
        "watches": [
            _serialize_watch(watch)
            for watch in sorted(
                unique_watches.values(), key=lambda watch: str(watch.pr)
            )
        ],
    }
    content = json.dumps(payload, indent=2) + "\n"
    state_dir.mkdir(parents=True, exist_ok=True)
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


def load_session(state_dir: pathlib.Path, session: str) -> SavedSession | None:
    """Load persisted watches and reviewers for ``session``, or ``None``."""
    path = state_file(state_dir, session)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning(
            "Could not read state file %s for session %s: %s",
            path,
            session,
            exc,
        )
        return None

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning(
            "Ignoring corrupt state file %s for session %s: %s",
            path,
            session,
            exc,
        )
        return None

    if not isinstance(payload, dict):
        logger.warning(
            "Ignoring state file %s for session %s: root must be a JSON object.",
            path,
            session,
        )
        return None

    version = payload.get("version")
    if type(version) is not int or version != STATE_VERSION:
        logger.warning(
            "Ignoring state file %s for session %s: unsupported version %r.",
            path,
            session,
            version,
        )
        return None

    raw_reviewers = payload.get("reviewers", [])
    if isinstance(raw_reviewers, list):
        reviewers = frozenset(
            reviewer.strip().lower()
            for reviewer in raw_reviewers
            if isinstance(reviewer, str) and reviewer.strip()
        )
    else:
        logger.warning(
            "Ignoring malformed reviewers in %s for session %s.",
            path,
            session,
        )
        reviewers = frozenset()

    raw_watches = payload.get("watches", [])
    if not isinstance(raw_watches, list):
        logger.warning(
            "Ignoring state file %s for session %s: watches must be a JSON array.",
            path,
            session,
        )
        return None

    watches: list[WatchState] = []
    seen_prs: set[PullRequestRef] = set()
    for entry in raw_watches:
        try:
            watch = _deserialize_watch(entry)
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning(
                "Skipping malformed watch entry in %s for session %s: %s",
                path,
                session,
                exc,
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

    if raw_watches and not watches:
        logger.warning(
            "Ignoring state file %s for session %s: all watch entries were malformed.",
            path,
            session,
        )
        return None

    return SavedSession(watches=tuple(watches), reviewers=reviewers)


def _serialize_watch(watch: WatchState) -> dict[str, Any]:
    return {
        "pr": {
            "owner": watch.pr.owner,
            "repo": watch.pr.repo,
            "number": watch.pr.number,
        },
        "snapshot": {
            "status": watch.snapshot.status.value,
            "mergeable": watch.snapshot.mergeable.value,
            "merge_state": watch.snapshot.merge_state.value,
            "head_oid": watch.snapshot.head_oid,
            "checks": watch.snapshot.checks.value,
            "title": watch.snapshot.title,
            "url": watch.snapshot.url,
        },
        "timeline_cursor": watch.timeline_cursor,
        "review_cursor": _format_datetime(watch.review_cursor),
        "subscribed_at": _format_datetime(watch.subscribed_at),
        "seen_comment_ids": sorted(watch.seen_comment_ids),
        "pending_review_ids": sorted(watch.pending_review_ids),
        "updated_at": watch.updated_at,
    }


def _deserialize_watch(raw: Any) -> WatchState:
    if not isinstance(raw, dict):
        raise ValueError("watch entry must be a JSON object.")

    raw_pr = raw.get("pr")
    if not isinstance(raw_pr, dict):
        raise ValueError("watch.pr must be a JSON object.")
    owner = raw_pr.get("owner")
    repo = raw_pr.get("repo")
    number = raw_pr.get("number")
    if not isinstance(owner, str) or not isinstance(repo, str):
        raise ValueError("watch.pr owner and repo must be strings.")
    pr = PullRequestRef(owner, repo, number)

    raw_snapshot = raw.get("snapshot")
    if not isinstance(raw_snapshot, dict):
        raise ValueError("watch.snapshot must be a JSON object.")
    snapshot = PullRequestSnapshot(
        status=_parse_enum(
            PullRequestStatus, raw_snapshot.get("status"), PullRequestStatus.UNKNOWN
        ),
        mergeable=_parse_enum(
            Mergeability, raw_snapshot.get("mergeable"), Mergeability.UNKNOWN
        ),
        merge_state=_parse_enum(
            MergeState, raw_snapshot.get("merge_state"), MergeState.UNKNOWN
        ),
        head_oid=_parse_str(raw_snapshot.get("head_oid", ""), "snapshot.head_oid"),
        checks=_parse_enum(CheckState, raw_snapshot.get("checks"), CheckState.UNKNOWN),
        title=_parse_str(raw_snapshot.get("title", ""), "snapshot.title"),
        url=_parse_str(raw_snapshot.get("url", ""), "snapshot.url"),
    )

    timeline_cursor = raw.get("timeline_cursor")
    if timeline_cursor is not None and not isinstance(timeline_cursor, str):
        raise ValueError("watch.timeline_cursor must be a string or null.")
    timeline_cursor = timeline_cursor or None

    review_cursor = _parse_datetime(raw.get("review_cursor"), "review_cursor")
    subscribed_at = _parse_datetime(raw.get("subscribed_at"), "subscribed_at")
    seen_comment_ids = _parse_positive_int_set(
        raw.get("seen_comment_ids", []), "seen_comment_ids"
    )
    pending_review_ids = _parse_positive_int_set(
        raw.get("pending_review_ids", []), "pending_review_ids"
    )
    updated_at = _parse_str(raw.get("updated_at", ""), "updated_at")

    return WatchState(
        pr=pr,
        snapshot=snapshot,
        timeline_cursor=timeline_cursor,
        review_cursor=review_cursor,
        subscribed_at=subscribed_at,
        seen_comment_ids=seen_comment_ids,
        pending_review_ids=pending_review_ids,
        updated_at=updated_at,
    )


def _format_datetime(value: datetime.datetime) -> str:
    return value.astimezone(datetime.UTC).isoformat()


def _parse_datetime(value: Any, field: str) -> datetime.datetime:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be an ISO 8601 timestamp string.")
    parsed = datetime.datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError(f"{field} must include a timezone.")
    try:
        return parsed.astimezone(datetime.UTC)
    except OverflowError as exc:
        raise ValueError(f"{field} timestamp is out of UTC range.") from exc


def _parse_enum(enum_cls: type[_EnumT], value: Any, default: _EnumT) -> _EnumT:
    if not isinstance(value, str):
        return default
    try:
        return enum_cls(value)
    except ValueError:
        return default


def _parse_str(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string.")
    return value


def _parse_positive_int_set(value: Any, field: str) -> frozenset[int]:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list of positive integers.")
    result: set[int] = set()
    for item in value:
        if type(item) is not int or item < 1:
            raise ValueError(f"{field} entries must be positive integers.")
        result.add(item)
    return frozenset(result)
