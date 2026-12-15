"""Domain records and their pure behavior."""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import enum
import re
from collections.abc import Iterable, Iterator
from typing import Any, ClassVar, Self, TypeAlias, TypeVar

__all__ = [
    "CLAUDE_SIGNATURE",
    "MAX_BODY_CHARS",
    "ActivityDetail",
    "ActivityEvent",
    "ActivityKind",
    "AuthoredPullRequest",
    "Baseline",
    "ChannelMessage",
    "CheckFailure",
    "CheckState",
    "ChecksDetail",
    "CommentDetail",
    "CommitDetail",
    "LifecycleDetail",
    "MergeState",
    "Mergeability",
    "MergeabilityDetail",
    "PendingBatch",
    "PollResult",
    "PullRequestRef",
    "PullRequestSnapshot",
    "PullRequestStatus",
    "ReviewComment",
    "ReviewDetail",
    "ReviewState",
    "ThreadCommentDetail",
    "TimelineDetail",
    "WatchState",
    "bound_body",
    "bound_diff_hunk",
    "coerce_enum",
    "contains_agent_signature",
    "has_agent_signature",
    "is_valid_session_id",
    "normalize_reviewers",
    "parse_utc_iso",
    "validate_session_id",
]


# --- Core domain records ------------------------------------------------------


@dataclasses.dataclass(frozen=True, slots=True, eq=False)
class PullRequestRef:
    owner: str
    repo: str
    number: int

    def __post_init__(self) -> None:
        if not _SLUG.fullmatch(self.owner) or not _SLUG.fullmatch(self.repo):
            raise ValueError("PR owner and repository must be valid GitHub names.")
        if type(self.number) is not int or self.number < 1:
            raise ValueError("PR number must be positive.")

    @property
    def sort_key(self) -> tuple[str, str, int]:
        """Canonical case-insensitive, numeric ordering key."""
        return (self.owner.lower(), self.repo.lower(), self.number)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, PullRequestRef):
            return NotImplemented
        return self.sort_key == other.sort_key

    def __hash__(self) -> int:
        return hash(self.sort_key)

    def __str__(self) -> str:
        return f"{self.owner}/{self.repo}#{self.number}"

    @classmethod
    def from_input(cls, value: str) -> Self:
        text = value.strip()
        if (match := _PR_URL.fullmatch(text)) or (match := _PR_REF.fullmatch(text)):
            owner, repo, number = match.groups()
            return cls(owner, repo, int(number))
        raise ValueError("Use a GitHub PR URL or OWNER/REPO#NUMBER.")


@dataclasses.dataclass(frozen=True, slots=True)
class PullRequestSnapshot:
    status: PullRequestStatus
    mergeable: Mergeability
    merge_state: MergeState
    head_oid: str
    checks: CheckState
    title: str
    url: str

    def __post_init__(self) -> None:
        fields = (
            (self.status, PullRequestStatus),
            (self.mergeable, Mergeability),
            (self.merge_state, MergeState),
            (self.checks, CheckState),
        )
        if any(not isinstance(value, kind) for value, kind in fields):
            raise TypeError("Snapshot status fields must use their enum types.")

    @property
    def is_terminal(self) -> bool:
        return self.status in {PullRequestStatus.CLOSED, PullRequestStatus.MERGED}

    def reconcile_with(self, previous: Self) -> Self:
        """Carry forward known check and mergeability states across UNKNOWN."""
        same_head = self.head_oid == previous.head_oid
        checks = (
            _keep_known(self.checks, previous.checks, CheckState.UNKNOWN)
            if same_head
            else self.checks
        )
        mergeable = _keep_known(
            self.mergeable, previous.mergeable, Mergeability.UNKNOWN
        )
        merge_state = _keep_known(
            self.merge_state, previous.merge_state, MergeState.UNKNOWN
        )
        unchanged = (
            checks is self.checks
            and mergeable is self.mergeable
            and merge_state is self.merge_state
        )
        if unchanged:
            return self
        return dataclasses.replace(
            self, checks=checks, mergeable=mergeable, merge_state=merge_state
        )

    def changes_from(
        self,
        previous: Self,
        timeline: tuple[TimelineDetail, ...],
        *,
        failed_checks: tuple[CheckFailure, ...] = (),
    ) -> tuple[ActivityDetail, ...]:
        changes: list[ActivityDetail] = []
        head_changed = bool(self.head_oid) and previous.head_oid != self.head_oid
        has_commit = any(isinstance(entry, CommitDetail) for entry in timeline)
        if head_changed and not has_commit:
            changes.append(CommitDetail(details_available=False))

        failed_on_new_head = head_changed and self.checks in {
            CheckState.FAILURE,
            CheckState.ERROR,
        }
        if self.checks is not CheckState.UNKNOWN and (
            previous.checks != self.checks or failed_on_new_head
        ):
            changes.append(
                ChecksDetail(previous.checks, self.checks, failed_checks=failed_checks)
            )

        merge_changed = (previous.mergeable, previous.merge_state) != (
            self.mergeable,
            self.merge_state,
        )
        both_unknown = (
            self.mergeable is Mergeability.UNKNOWN
            and self.merge_state is MergeState.UNKNOWN
        )
        if merge_changed and not both_unknown:
            changes.append(MergeabilityDetail(self.mergeable, self.merge_state))

        lifecycle = _lifecycle_transition(previous.status, self.status)
        if lifecycle is not None and not any(e.kind is lifecycle for e in timeline):
            changes.append(LifecycleDetail(lifecycle))
        return tuple(changes)


@dataclasses.dataclass(frozen=True, slots=True)
class WatchState:
    pr: PullRequestRef
    snapshot: PullRequestSnapshot
    timeline_cursor: str | None
    review_cursor: datetime.datetime
    subscribed_at: datetime.datetime
    seen_comment_ids: frozenset[int] = frozenset()
    #: Reviews unsubmitted at subscription. Their comments predate the
    #: subscription but are new to the session once the review is submitted.
    pending_review_ids: frozenset[int] = frozenset()
    updated_at: str = ""

    def __post_init__(self) -> None:
        if any(t.utcoffset() is None for t in (self.review_cursor, self.subscribed_at)):
            raise ValueError("Watch times must include a timezone.")
        if self.review_cursor < self.subscribed_at:
            raise ValueError("Review cursor cannot predate the subscription.")

    def events_from(
        self, result: PollResult, reviewers: frozenset[str]
    ) -> Iterator[ActivityEvent]:
        reconciled = result.snapshot.reconcile_with(self.snapshot)
        timeline = result.timeline_entries
        if reconciled.status is PullRequestStatus.MERGED:
            timeline = tuple(e for e in timeline if e.kind is not ActivityKind.CLOSED)

        changes = reconciled.changes_from(
            self.snapshot, timeline, failed_checks=result.failed_checks
        )
        new_comments = [
            c for c in result.review_comments if self._is_new_review_comment(c)
        ]
        events = [
            *(ActivityEvent.from_timeline(self.pr, reconciled, e) for e in timeline),
            *(ActivityEvent(self.pr, reconciled, change) for change in changes),
            *(
                ActivityEvent.from_review_comment(self.pr, reconciled, c)
                for c in new_comments
            ),
        ]
        return (event.for_reviewers(reviewers) for event in events)

    def _is_new_review_comment(self, comment: ReviewComment) -> bool:
        if comment.comment_id in self.seen_comment_ids:
            return False
        return (
            comment.created_at >= self.subscribed_at
            or comment.review_id in self.pending_review_ids
        )

    def after_poll(self, result: PollResult) -> Self:
        seen = self.seen_comment_ids.union(c.comment_id for c in result.review_comments)
        return dataclasses.replace(
            self,
            snapshot=result.snapshot.reconcile_with(self.snapshot),
            timeline_cursor=result.timeline_cursor,
            review_cursor=result.review_cursor,
            seen_comment_ids=seen,
            updated_at=result.updated_at or self.updated_at,
        )

    def as_dict(self) -> dict[str, str]:
        return {
            "pr": str(self.pr),
            "title": self.snapshot.title,
            "url": self.snapshot.url,
        }


@dataclasses.dataclass(frozen=True, slots=True)
class Baseline:
    snapshot: PullRequestSnapshot
    timeline_cursor: str | None
    review_cursor: datetime.datetime
    pending_review_ids: frozenset[int] = frozenset()
    updated_at: str = ""

    def watch(self, pr: PullRequestRef) -> WatchState:
        return WatchState(
            pr=pr,
            snapshot=self.snapshot,
            timeline_cursor=self.timeline_cursor,
            review_cursor=self.review_cursor,
            subscribed_at=self.review_cursor,
            pending_review_ids=self.pending_review_ids,
            updated_at=self.updated_at,
        )


@dataclasses.dataclass(frozen=True, slots=True)
class PollResult:
    snapshot: PullRequestSnapshot
    timeline_cursor: str | None
    review_cursor: datetime.datetime
    timeline_entries: tuple[TimelineDetail, ...]
    review_comments: tuple[ReviewComment, ...]
    failed_checks: tuple[CheckFailure, ...] = ()
    updated_at: str = ""


@dataclasses.dataclass(frozen=True, slots=True)
class ActivityEvent:
    pr: PullRequestRef
    snapshot: PullRequestSnapshot
    detail: ActivityDetail
    actionable: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.detail, ActivityDetail):
            raise TypeError("ActivityEvent.detail must be an ActivityDetail.")

    @classmethod
    def from_timeline(
        cls, pr: PullRequestRef, snapshot: PullRequestSnapshot, entry: TimelineDetail
    ) -> Self:
        if not isinstance(entry, TimelineDetail):
            raise TypeError("Timeline entry must be a TimelineDetail.")
        return cls(pr, snapshot, entry.bounded())

    @classmethod
    def from_review_comment(
        cls, pr: PullRequestRef, snapshot: PullRequestSnapshot, comment: ReviewComment
    ) -> Self:
        detail = ThreadCommentDetail(
            comment_id=comment.comment_id,
            body=bound_body(comment.body) if comment.body.strip() else "",
            actor=comment.actor,
            signed=has_agent_signature(comment.body),
            review_id=comment.review_id,
            in_reply_to_id=comment.in_reply_to_id,
            path=comment.path,
            line=comment.line,
            diff_hunk=bound_diff_hunk(comment.diff_hunk) if comment.diff_hunk else "",
            url=comment.url,
        )
        return cls(pr, snapshot, detail)

    def for_reviewers(self, reviewers: frozenset[str]) -> Self:
        """Mark the event actionable when it is an unsigned reviewer request."""
        return dataclasses.replace(
            self, actionable=self.detail.is_actionable(reviewers)
        )

    @property
    def kind(self) -> ActivityKind:
        return self.detail.kind

    @property
    def actor(self) -> str:
        return self.detail.actor

    @property
    def summary(self) -> str:
        collapsed = " ".join(self.detail.summary_text().split())
        return collapsed if len(collapsed) <= 180 else collapsed[:179] + "…"

    @property
    def summary_line(self) -> str:
        line = f"{self.kind}: {self.summary}"
        return f"{line} (by {self.actor})" if self.actor else line

    def as_dict(self) -> dict[str, Any]:
        extras = {k: v for k, v in self.detail.wire_fields().items() if v is not None}
        return {
            "pr": str(self.pr),
            "url": self.snapshot.url,
            "title": self.snapshot.title,
            "kind": self.kind,
            "summary": self.summary,
            "actor": self.actor,
            "actionable": self.actionable,
            **extras,
        }


@dataclasses.dataclass(frozen=True, slots=True)
class PendingBatch:
    events: tuple[ActivityEvent, ...]
    dropped_events: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "events": [event.as_dict() for event in self.events],
            "dropped_events": self.dropped_events,
        }


@dataclasses.dataclass(frozen=True, slots=True)
class ChannelMessage:
    pr: PullRequestRef
    events: tuple[ActivityEvent, ...]

    def __post_init__(self) -> None:
        if not self.events or any(event.pr != self.pr for event in self.events):
            raise ValueError("A channel message needs events from one PR.")

    @classmethod
    def from_events(cls, events: tuple[ActivityEvent, ...]) -> tuple[Self, ...]:
        grouped: dict[PullRequestRef, list[ActivityEvent]] = {}
        for event in events:
            grouped.setdefault(event.pr, []).append(event)
        return tuple(cls(pr, tuple(group)) for pr, group in grouped.items())

    @property
    def content(self) -> str:
        first = self.events[0]
        details = "; ".join(event.summary_line for event in self.events)
        return (
            f"{first.pr}: {first.snapshot.title}\n"
            f"{details}\n"
            f"{first.snapshot.url}\n"
            "Handle it as the ghark server instructions describe."
        )

    @property
    def repo(self) -> str:
        return f"{self.pr.owner}/{self.pr.repo}"

    @property
    def number(self) -> str:
        return str(self.pr.number)

    @property
    def event_count(self) -> int:
        return len(self.events)

    def as_dict(self) -> dict[str, str | dict[str, str]]:
        return {
            "content": self.content,
            "meta": {
                "repo": self.repo,
                "number": self.number,
                "event_count": str(self.event_count),
            },
        }


@dataclasses.dataclass(frozen=True, slots=True)
class AuthoredPullRequest:
    """An open pull request by the token's owner, with its head branch name."""

    pr: PullRequestRef
    head_branch: str


@dataclasses.dataclass(frozen=True, slots=True)
class CheckFailure:
    name: str
    conclusion: str
    url: str = ""

    def as_dict(self) -> dict[str, str]:
        result = {"name": self.name, "conclusion": self.conclusion}
        if self.url:
            result["url"] = self.url
        return result


@dataclasses.dataclass(frozen=True, slots=True)
class ReviewComment:
    comment_id: int
    created_at: datetime.datetime
    body: str
    actor: str
    review_id: int | None = None
    path: str = ""
    line: int | None = None
    diff_hunk: str = ""
    in_reply_to_id: int | None = None
    url: str = ""

    def __post_init__(self) -> None:
        if type(self.comment_id) is not int or self.comment_id < 1:
            raise ValueError("Review comment ID must be positive.")
        if self.created_at.utcoffset() is None:
            raise ValueError("Review comment time must include a timezone.")


# --- Enums --------------------------------------------------------------------


class ActivityKind(enum.StrEnum):
    COMMIT = "commit"
    REVIEW = "review"
    COMMENT = "comment"
    THREAD_COMMENT = "thread_comment"
    CHECKS = "checks"
    MERGEABILITY = "mergeability"
    CLOSED = "closed"
    MERGED = "merged"
    REOPENED = "reopened"


class ReviewState(enum.StrEnum):
    APPROVED = "APPROVED"
    CHANGES_REQUESTED = "CHANGES_REQUESTED"
    COMMENTED = "COMMENTED"
    DISMISSED = "DISMISSED"
    PENDING = "PENDING"
    REVIEWED = "REVIEWED"
    UNKNOWN = "UNKNOWN"


class PullRequestStatus(enum.StrEnum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    MERGED = "MERGED"
    UNKNOWN = "UNKNOWN"


class Mergeability(enum.StrEnum):
    MERGEABLE = "MERGEABLE"
    CONFLICTING = "CONFLICTING"
    UNKNOWN = "UNKNOWN"


class MergeState(enum.StrEnum):
    BEHIND = "BEHIND"
    BLOCKED = "BLOCKED"
    CLEAN = "CLEAN"
    DIRTY = "DIRTY"
    DRAFT = "DRAFT"
    HAS_HOOKS = "HAS_HOOKS"
    UNKNOWN = "UNKNOWN"
    UNSTABLE = "UNSTABLE"


class CheckState(enum.StrEnum):
    ERROR = "ERROR"
    EXPECTED = "EXPECTED"
    FAILURE = "FAILURE"
    PENDING = "PENDING"
    SUCCESS = "SUCCESS"
    UNKNOWN = "UNKNOWN"


# --- Typed event payloads -----------------------------------------------------


class _Detail:
    __slots__ = ()
    actor: ClassVar[str] = ""

    def bounded(self) -> Self:
        return self

    def is_actionable(self, _reviewers: frozenset[str]) -> bool:
        return False

    def wire_fields(self) -> dict[str, Any]:
        return {}


@dataclasses.dataclass(frozen=True, slots=True)
class CommitDetail(_Detail):
    kind: ClassVar[ActivityKind] = ActivityKind.COMMIT
    headline: str = ""
    actor: str = ""
    details_available: bool = True

    def summary_text(self) -> str:
        if self.headline.strip():
            return self.headline
        return (
            "New commit"
            if self.details_available
            else "Pull request head changed; commit details unavailable"
        )


class _BodyDetail(_Detail):
    __slots__ = ()
    body: str
    signed: bool

    def bounded(self) -> Self:
        return dataclasses.replace(
            self,
            body=bound_body(self.body) if self.body.strip() else "",
            signed=self.signed or has_agent_signature(self.body),
        )


@dataclasses.dataclass(frozen=True, slots=True)
class CommentDetail(_BodyDetail):
    kind: ClassVar[ActivityKind] = ActivityKind.COMMENT
    actor: str = ""
    body: str = ""
    signed: bool = False
    comment_id: int | None = None
    url: str = ""

    def is_actionable(self, reviewers: frozenset[str]) -> bool:
        return _is_reviewer_request(self.actor, self.body, self.signed, reviewers)

    def summary_text(self) -> str:
        return self.body

    def wire_fields(self) -> dict[str, Any]:
        return {
            "body": self.body if self.body.strip() else None,
            "comment_id": self.comment_id,
            "comment_url": self.url or None,
        }


@dataclasses.dataclass(frozen=True, slots=True)
class ReviewDetail(_BodyDetail):
    kind: ClassVar[ActivityKind] = ActivityKind.REVIEW
    actor: str = ""
    state: ReviewState = ReviewState.REVIEWED
    body: str = ""
    signed: bool = False
    review_id: int | None = None
    url: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.state, ReviewState):
            raise TypeError("ReviewDetail.state must be a ReviewState.")

    def is_actionable(self, reviewers: frozenset[str]) -> bool:
        ignored = self.state is ReviewState.DISMISSED or (
            self.state is ReviewState.APPROVED and not self.body.strip()
        )
        return not ignored and _is_reviewer_request(
            self.actor, self.body, self.signed, reviewers
        )

    def summary_text(self) -> str:
        return f"{self.state}: {self.body}" if self.body.strip() else str(self.state)

    def wire_fields(self) -> dict[str, Any]:
        return {
            "body": self.body if self.body.strip() else None,
            "review_id": self.review_id,
            "comment_url": self.url or None,
            "review_state": self.state,
        }


@dataclasses.dataclass(frozen=True, slots=True)
class ThreadCommentDetail(_Detail):
    kind: ClassVar[ActivityKind] = ActivityKind.THREAD_COMMENT
    comment_id: int
    body: str = ""
    actor: str = ""
    signed: bool = False
    review_id: int | None = None
    in_reply_to_id: int | None = None
    path: str = ""
    line: int | None = None
    diff_hunk: str = ""
    url: str = ""

    def __post_init__(self) -> None:
        if type(self.comment_id) is not int or self.comment_id < 1:
            raise ValueError("Thread comment ID must be positive.")

    def is_actionable(self, reviewers: frozenset[str]) -> bool:
        return _is_reviewer_request(self.actor, self.body, self.signed, reviewers)

    def summary_text(self) -> str:
        return self.body

    def wire_fields(self) -> dict[str, Any]:
        return {
            "body": self.body if self.body.strip() else None,
            "comment_id": self.comment_id,
            "in_reply_to_id": self.in_reply_to_id,
            "review_id": self.review_id,
            "path": self.path or None,
            "line": self.line,
            "diff_hunk": self.diff_hunk or None,
            "comment_url": self.url or None,
        }


@dataclasses.dataclass(frozen=True, slots=True)
class ChecksDetail(_Detail):
    kind: ClassVar[ActivityKind] = ActivityKind.CHECKS
    previous: CheckState
    current: CheckState
    failed_checks: tuple[CheckFailure, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.previous, CheckState) or not isinstance(
            self.current, CheckState
        ):
            raise TypeError("ChecksDetail states must use CheckState.")

    def summary_text(self) -> str:
        return f"Checks: {self.previous} → {self.current}"

    def wire_fields(self) -> dict[str, Any]:
        return {
            "failed_checks": [check.as_dict() for check in self.failed_checks] or None
        }


@dataclasses.dataclass(frozen=True, slots=True)
class MergeabilityDetail(_Detail):
    kind: ClassVar[ActivityKind] = ActivityKind.MERGEABILITY
    mergeable: Mergeability
    merge_state: MergeState

    def __post_init__(self) -> None:
        if not isinstance(self.mergeable, Mergeability) or not isinstance(
            self.merge_state, MergeState
        ):
            raise TypeError(
                "MergeabilityDetail fields must use Mergeability and MergeState."
            )

    def summary_text(self) -> str:
        return f"Merge state: {self.mergeable}, {self.merge_state}"


@dataclasses.dataclass(frozen=True, slots=True)
class LifecycleDetail(_Detail):
    kind: ActivityKind
    actor: str = ""

    def __post_init__(self) -> None:
        if self.kind not in _LIFECYCLE_VERBS:
            raise ValueError(
                "LifecycleDetail.kind must be CLOSED, MERGED, or REOPENED."
            )

    def summary_text(self) -> str:
        return f"Pull request {_LIFECYCLE_VERBS[self.kind]}"


TimelineDetail: TypeAlias = (
    CommitDetail | CommentDetail | ReviewDetail | LifecycleDetail
)
ActivityDetail: TypeAlias = (
    CommitDetail
    | CommentDetail
    | ReviewDetail
    | ThreadCommentDetail
    | ChecksDetail
    | MergeabilityDetail
    | LifecycleDetail
)


# --- Shared pure utilities ----------------------------------------------------


CLAUDE_SIGNATURE = "Generated with [Claude Code]"
MAX_BODY_CHARS = 8_000

_EnumT = TypeVar("_EnumT", bound=enum.StrEnum)


def parse_utc_iso(value: Any) -> datetime.datetime:
    """Parse a timezone-aware ISO 8601 timestamp string into UTC."""
    if not isinstance(value, str) or not value:
        raise ValueError("Timestamp must be an ISO 8601 string.")
    parsed = datetime.datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("Timestamp must include a timezone.")
    try:
        return parsed.astimezone(datetime.UTC)
    except OverflowError as exc:
        raise ValueError("Timestamp is out of UTC range.") from exc


def normalize_reviewers(values: Iterable[str]) -> frozenset[str]:
    """Normalize reviewer logins to non-empty lowercase names."""
    return frozenset(
        stripped.lower() for value in values if (stripped := value.strip())
    )


def coerce_enum(
    enum_type: type[_EnumT],
    value: Any,
    default: _EnumT,
    *,
    blank: _EnumT | None = None,
) -> _EnumT:
    """Coerce ``value`` to ``enum_type``, falling back to ``default`` (or ``blank``)."""
    if isinstance(value, enum_type):
        return value
    if isinstance(value, str):
        text = value.strip() if blank is not None else value
        if blank is not None and not text:
            return blank
        with contextlib.suppress(ValueError):
            return enum_type(text)
        return default
    return default if blank is None else blank


def bound_body(text: str, *, max_chars: int = MAX_BODY_CHARS) -> str:
    """Bound an event body while preserving formatting within the limit."""
    if max_chars < 1:
        raise ValueError("Body limit must be positive.")
    if len(text) <= max_chars:
        return text
    if max_chars > len(_BODY_TRUNCATED):
        return text[: max_chars - len(_BODY_TRUNCATED)] + _BODY_TRUNCATED
    return "…" if max_chars == 1 else text[: max_chars - 1] + "…"


def bound_diff_hunk(hunk: str, *, max_lines: int = 20, max_chars: int = 2_000) -> str:
    """Bound a diff hunk by keeping its trailing context near the commented line."""
    if max_lines < 1 or max_chars < 1:
        raise ValueError("Diff hunk bounds must be positive.")
    lines = hunk.splitlines()
    truncated = len(lines) > max_lines
    tail_text = "\n".join(lines[-max_lines:]) if truncated else hunk
    bounded = f"…\n{tail_text}" if truncated else tail_text
    if len(bounded) <= max_chars:
        return bounded
    if truncated and max_chars > 2:
        return "…\n" + tail_text[-(max_chars - 2) :]
    tail = tail_text[-(max_chars - 1) :] if max_chars > 1 else ""
    return "…" + tail


def contains_agent_signature(text: str) -> bool:
    """Whether ``CLAUDE_SIGNATURE`` appears anywhere in ``text``."""
    return CLAUDE_SIGNATURE.lower() in text.lower()


def has_agent_signature(text: str) -> bool:
    """Whether ``CLAUDE_SIGNATURE`` is on the last non-empty, non-quoted line."""
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped or stripped.startswith(">"):
            continue
        return contains_agent_signature(stripped)
    return False


def is_valid_session_id(session: str) -> bool:
    """Whether ``session`` is a safe ASCII session identifier for state filenames."""
    return isinstance(session, str) and bool(_SESSION_ID.fullmatch(session))


def validate_session_id(session: str) -> str:
    """Return ``session`` if valid for state filenames, else raise ``ValueError``."""
    if not is_valid_session_id(session):
        raise ValueError(f"Invalid session ID: {session!r}")
    return session


# --- Internal helpers & constants ---------------------------------------------


def _keep_known(current: _EnumT, previous: _EnumT, unknown: _EnumT) -> _EnumT:
    return previous if current is unknown and previous is not unknown else current


def _is_reviewer_request(
    actor: str, body: str, signed: bool, reviewers: frozenset[str]
) -> bool:
    return actor.lower() in reviewers and not (signed or has_agent_signature(body))


def _lifecycle_transition(
    previous: PullRequestStatus, current: PullRequestStatus
) -> ActivityKind | None:
    if previous is current:
        return None
    if current is PullRequestStatus.CLOSED:
        return ActivityKind.CLOSED
    if current is PullRequestStatus.MERGED:
        return ActivityKind.MERGED
    if current is PullRequestStatus.OPEN and previous is PullRequestStatus.CLOSED:
        return ActivityKind.REOPENED
    return None


_LIFECYCLE_VERBS: dict[ActivityKind, str] = {
    ActivityKind.CLOSED: "closed",
    ActivityKind.MERGED: "merged",
    ActivityKind.REOPENED: "reopened",
}
_BODY_TRUNCATED = "\n… [truncated]"
_SESSION_ID = re.compile(r"[\w-]{1,128}", re.ASCII)
_SLUG = re.compile(r"[A-Za-z0-9_.-]+")
_PR_URL = re.compile(
    r"^https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/([1-9]\d*)"
    r"(?:/(?:files|commits(?:/[0-9a-fA-F]+)?|checks))?/?(?:\?[^#]*)?(?:#.*)?$"
)
_PR_REF = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#([1-9]\d*)$")
