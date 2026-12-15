"""Domain records and their pure behavior."""

import contextlib
import dataclasses
import datetime
import enum
import itertools
import re
from collections.abc import Iterable, Iterator
from typing import Any, Self, TypeAlias, TypeVar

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
    "validate_session_id",
]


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
        value = value.strip()
        if (match := _PR_URL.fullmatch(value)) or (match := _PR_REF.fullmatch(value)):
            owner, repo, number = match.groups()
        else:
            raise ValueError("Use a GitHub PR URL or OWNER/REPO#NUMBER.")
        return cls(owner, repo, int(number))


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


@dataclasses.dataclass(frozen=True, slots=True)
class CommitDetail:
    headline: str = ""
    actor: str = ""
    details_available: bool = True

    @property
    def kind(self) -> ActivityKind:
        return ActivityKind.COMMIT


@dataclasses.dataclass(frozen=True, slots=True)
class CommentDetail:
    actor: str = ""
    body: str = ""
    signed: bool = False
    comment_id: int | None = None
    url: str = ""

    @property
    def kind(self) -> ActivityKind:
        return ActivityKind.COMMENT


@dataclasses.dataclass(frozen=True, slots=True)
class ReviewDetail:
    actor: str = ""
    state: ReviewState = ReviewState.REVIEWED
    body: str = ""
    signed: bool = False
    review_id: int | None = None
    url: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.state, ReviewState):
            raise TypeError("ReviewDetail.state must be a ReviewState.")

    @property
    def kind(self) -> ActivityKind:
        return ActivityKind.REVIEW


@dataclasses.dataclass(frozen=True, slots=True)
class ThreadCommentDetail:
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

    @property
    def kind(self) -> ActivityKind:
        return ActivityKind.THREAD_COMMENT


@dataclasses.dataclass(frozen=True, slots=True)
class ChecksDetail:
    previous: CheckState
    current: CheckState
    failed_checks: tuple[CheckFailure, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.previous, CheckState) or not isinstance(
            self.current, CheckState
        ):
            raise TypeError("ChecksDetail states must use CheckState.")

    @property
    def kind(self) -> ActivityKind:
        return ActivityKind.CHECKS


@dataclasses.dataclass(frozen=True, slots=True)
class MergeabilityDetail:
    mergeable: Mergeability
    merge_state: MergeState

    def __post_init__(self) -> None:
        if not isinstance(self.mergeable, Mergeability) or not isinstance(
            self.merge_state, MergeState
        ):
            raise TypeError(
                "MergeabilityDetail fields must use Mergeability and MergeState."
            )

    @property
    def kind(self) -> ActivityKind:
        return ActivityKind.MERGEABILITY


@dataclasses.dataclass(frozen=True, slots=True)
class LifecycleDetail:
    kind: ActivityKind
    actor: str = ""

    def __post_init__(self) -> None:
        if self.kind not in _LIFECYCLE_VERBS:
            raise ValueError(
                "LifecycleDetail.kind must be CLOSED, MERGED, or REOPENED."
            )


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
        checks = (
            previous.checks
            if self.checks is CheckState.UNKNOWN
            and previous.checks is not CheckState.UNKNOWN
            and self.head_oid == previous.head_oid
            else self.checks
        )
        mergeable = (
            previous.mergeable
            if self.mergeable is Mergeability.UNKNOWN
            and previous.mergeable is not Mergeability.UNKNOWN
            else self.mergeable
        )
        merge_state = (
            previous.merge_state
            if self.merge_state is MergeState.UNKNOWN
            and previous.merge_state is not MergeState.UNKNOWN
            else self.merge_state
        )
        if (
            checks is self.checks
            and mergeable is self.mergeable
            and merge_state is self.merge_state
        ):
            return self
        return dataclasses.replace(
            self,
            checks=checks,
            mergeable=mergeable,
            merge_state=merge_state,
        )

    def changes_from(
        self,
        previous: Self,
        timeline: tuple[TimelineDetail, ...],
        *,
        failed_checks: tuple[CheckFailure, ...] = (),
    ) -> tuple[ActivityDetail, ...]:
        changes: list[ActivityDetail] = []
        has_commit = any(isinstance(entry, CommitDetail) for entry in timeline)
        if self.head_oid and previous.head_oid != self.head_oid and not has_commit:
            changes.append(CommitDetail(details_available=False))
        if self.checks is not CheckState.UNKNOWN and (
            previous.checks != self.checks
            or (
                bool(self.head_oid)
                and previous.head_oid != self.head_oid
                and self.checks in {CheckState.FAILURE, CheckState.ERROR}
            )
        ):
            changes.append(
                ChecksDetail(
                    previous=previous.checks,
                    current=self.checks,
                    failed_checks=failed_checks,
                )
            )
        if (previous.mergeable, previous.merge_state) != (
            self.mergeable,
            self.merge_state,
        ) and not (
            self.mergeable is Mergeability.UNKNOWN
            and self.merge_state is MergeState.UNKNOWN
        ):
            changes.append(
                MergeabilityDetail(
                    mergeable=self.mergeable,
                    merge_state=self.merge_state,
                )
            )

        lifecycle_kind = _lifecycle_transition(previous.status, self.status)
        if lifecycle_kind is not None and not any(
            entry.kind is lifecycle_kind for entry in timeline
        ):
            changes.append(LifecycleDetail(lifecycle_kind))
        return tuple(changes)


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
        cls,
        pr: PullRequestRef,
        snapshot: PullRequestSnapshot,
        entry: TimelineDetail,
    ) -> Self:
        match entry:
            case (
                CommentDetail(body=raw_body, signed=signed)
                | ReviewDetail(body=raw_body, signed=signed)
            ):
                detail: ActivityDetail = dataclasses.replace(
                    entry,
                    body=bound_body(raw_body) if raw_body.strip() else "",
                    signed=signed or has_agent_signature(raw_body),
                )
            case CommitDetail() | LifecycleDetail():
                detail = entry
            case _:
                raise TypeError("Timeline entry must be a TimelineDetail.")
        return cls(pr, snapshot, detail)

    @classmethod
    def from_review_comment(
        cls,
        pr: PullRequestRef,
        snapshot: PullRequestSnapshot,
        comment: ReviewComment,
    ) -> Self:
        return cls(
            pr,
            snapshot,
            ThreadCommentDetail(
                comment_id=comment.comment_id,
                body=bound_body(comment.body) if comment.body.strip() else "",
                actor=comment.actor,
                signed=has_agent_signature(comment.body),
                review_id=comment.review_id,
                in_reply_to_id=comment.in_reply_to_id,
                path=comment.path,
                line=comment.line,
                diff_hunk=(
                    bound_diff_hunk(comment.diff_hunk) if comment.diff_hunk else ""
                ),
                url=comment.url,
            ),
        )

    def for_reviewers(self, reviewers: frozenset[str]) -> Self:
        """Mark the event actionable when it is a reviewer's request.

        Claude posts with the reviewer's token, so its own comments carry the
        reviewer's login; the agent signature tells them apart.
        """
        match self.detail:
            case ReviewDetail(actor=actor, state=state, body=body, signed=signed):
                ignored = state is ReviewState.DISMISSED or (
                    state is ReviewState.APPROVED and not body.strip()
                )
                actionable = (
                    actor.lower() in reviewers
                    and not ignored
                    and not (signed or has_agent_signature(body))
                )
            case (
                CommentDetail(actor=actor, body=body, signed=signed)
                | ThreadCommentDetail(actor=actor, body=body, signed=signed)
            ):
                actionable = actor.lower() in reviewers and not (
                    signed or has_agent_signature(body)
                )
            case (
                CommitDetail()
                | ChecksDetail()
                | MergeabilityDetail()
                | LifecycleDetail()
            ):
                actionable = False
        return dataclasses.replace(self, actionable=actionable)

    @property
    def kind(self) -> ActivityKind:
        return self.detail.kind

    @property
    def actor(self) -> str:
        match self.detail:
            case (
                CommitDetail(actor=actor)
                | CommentDetail(actor=actor)
                | ReviewDetail(actor=actor)
                | ThreadCommentDetail(actor=actor)
                | LifecycleDetail(actor=actor)
            ):
                return actor
            case ChecksDetail() | MergeabilityDetail():
                return ""

    @property
    def summary(self) -> str:
        collapsed = " ".join(_summary_text(self.detail).split())
        return collapsed if len(collapsed) <= 180 else collapsed[:179] + "…"

    @property
    def summary_line(self) -> str:
        line = f"{self.kind}: {self.summary}"
        return f"{line} (by {self.actor})" if self.actor else line

    @property
    def header(self) -> str:
        return f"{self.pr}: {self.snapshot.title}"

    @property
    def title(self) -> str:
        return self.snapshot.title

    @property
    def url(self) -> str:
        return self.snapshot.url

    def as_dict(self) -> dict[str, Any]:
        return {
            "pr": str(self.pr),
            "url": self.snapshot.url,
            "title": self.snapshot.title,
            "kind": self.kind,
            "summary": self.summary,
            "actor": self.actor,
            "actionable": self.actionable,
            **{
                key: value
                for key, value in _detail_fields(self.detail)
                if value is not None
            },
        }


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
        times = (self.review_cursor, self.subscribed_at)
        if any(value.utcoffset() is None for value in times):
            raise ValueError("Watch times must include a timezone.")
        if self.review_cursor < self.subscribed_at:
            raise ValueError("Review cursor cannot predate the subscription.")

    def events_from(
        self, result: PollResult, reviewers: frozenset[str]
    ) -> Iterator[ActivityEvent]:
        reconciled = result.snapshot.reconcile_with(self.snapshot)
        timeline = result.timeline_entries
        if reconciled.status is PullRequestStatus.MERGED:
            timeline = tuple(
                entry for entry in timeline if entry.kind is not ActivityKind.CLOSED
            )

        entries = itertools.chain(
            (
                ActivityEvent.from_timeline(self.pr, reconciled, entry)
                for entry in timeline
            ),
            (
                ActivityEvent(self.pr, reconciled, change)
                for change in reconciled.changes_from(
                    self.snapshot,
                    timeline,
                    failed_checks=result.failed_checks,
                )
            ),
            (
                ActivityEvent.from_review_comment(self.pr, reconciled, comment)
                for comment in result.review_comments
                if comment.comment_id not in self.seen_comment_ids
                and (
                    comment.created_at >= self.subscribed_at
                    or comment.review_id in self.pending_review_ids
                )
            ),
        )
        return (event.for_reviewers(reviewers) for event in entries)

    def after_poll(self, result: PollResult) -> Self:
        return dataclasses.replace(
            self,
            snapshot=result.snapshot.reconcile_with(self.snapshot),
            timeline_cursor=result.timeline_cursor,
            review_cursor=result.review_cursor,
            seen_comment_ids=self.seen_comment_ids.union(
                comment.comment_id for comment in result.review_comments
            ),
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
        return (
            f"{first.header}\n"
            f"{'; '.join(event.summary_line for event in self.events)}\n"
            f"{first.url}\n"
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


CLAUDE_SIGNATURE = "Generated with [Claude Code]"
MAX_BODY_CHARS = 8_000


def normalize_reviewers(values: Iterable[str]) -> frozenset[str]:
    """Normalize reviewer logins to non-empty lowercase names."""
    return frozenset(
        stripped.lower() for value in values if (stripped := value.strip())
    )


_EnumT = TypeVar("_EnumT", bound=enum.StrEnum)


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
    truncated_lines = len(lines) > max_lines
    tail_text = "\n".join(lines[-max_lines:]) if truncated_lines else hunk
    bounded = f"…\n{tail_text}" if truncated_lines else tail_text
    if len(bounded) > max_chars:
        if truncated_lines and max_chars > 2:
            return "…\n" + tail_text[-(max_chars - 2) :]
        tail = tail_text[-(max_chars - 1) :] if max_chars > 1 else ""
        return "…" + tail
    return bounded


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


def _summary_text(detail: ActivityDetail) -> str:
    match detail:
        case CommitDetail(headline=headline, details_available=available):
            if headline.strip():
                return headline
            return (
                "New commit"
                if available
                else "Pull request head changed; commit details unavailable"
            )
        case CommentDetail(body=body) | ThreadCommentDetail(body=body):
            return body
        case ReviewDetail(state=state, body=body):
            return f"{state}: {body}" if body.strip() else str(state)
        case ChecksDetail(previous=previous, current=current):
            return f"Checks: {previous} → {current}"
        case MergeabilityDetail(mergeable=mergeable, merge_state=merge_state):
            return f"Merge state: {mergeable}, {merge_state}"
        case LifecycleDetail(kind=kind):
            return f"Pull request {_LIFECYCLE_VERBS[kind]}"


def _detail_fields(detail: ActivityDetail) -> tuple[tuple[str, Any], ...]:
    match detail:
        case CommentDetail():
            return (
                ("body", detail.body if detail.body.strip() else None),
                ("comment_id", detail.comment_id),
                ("comment_url", detail.url or None),
            )
        case ReviewDetail():
            return (
                ("body", detail.body if detail.body.strip() else None),
                ("review_id", detail.review_id),
                ("comment_url", detail.url or None),
                ("review_state", detail.state),
            )
        case ThreadCommentDetail():
            return (
                ("body", detail.body if detail.body.strip() else None),
                ("comment_id", detail.comment_id),
                ("in_reply_to_id", detail.in_reply_to_id),
                ("review_id", detail.review_id),
                ("path", detail.path or None),
                ("line", detail.line),
                ("diff_hunk", detail.diff_hunk or None),
                ("comment_url", detail.url or None),
            )
        case ChecksDetail():
            return (
                (
                    "failed_checks",
                    [check.as_dict() for check in detail.failed_checks] or None,
                ),
            )
        case CommitDetail() | MergeabilityDetail() | LifecycleDetail():
            return ()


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
