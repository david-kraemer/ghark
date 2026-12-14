"""Domain records and their pure behavior."""

import dataclasses
import datetime
import enum
import itertools
import re
from collections.abc import Iterator
from typing import Any, Self

__all__ = [
    "CLAUDE_SIGNATURE",
    "MAX_BODY_CHARS",
    "ActivityEvent",
    "ActivityKind",
    "AuthoredPullRequest",
    "Baseline",
    "ChannelMessage",
    "CheckFailure",
    "CheckState",
    "MergeState",
    "Mergeability",
    "PendingBatch",
    "PollResult",
    "PullRequestRef",
    "PullRequestSnapshot",
    "PullRequestStatus",
    "ReviewComment",
    "SnapshotChange",
    "TimelineEntry",
    "WatchState",
    "bound_body",
    "bound_diff_hunk",
    "contains_agent_signature",
    "has_agent_signature",
    "is_valid_session_id",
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

    def _identity(self) -> tuple[str, str, int]:
        return (self.owner.lower(), self.repo.lower(), self.number)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, PullRequestRef):
            return NotImplemented
        return self._identity() == other._identity()

    def __hash__(self) -> int:
        return hash(self._identity())

    def __str__(self) -> str:
        return f"{self.owner}/{self.repo}#{self.number}"

    @classmethod
    def from_input(cls, value: str) -> Self:
        value = value.strip()
        if match := _PR_URL.fullmatch(value):
            owner, repo, number = match.groups()
        elif match := _PR_REF.fullmatch(value):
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
class TimelineEntry:
    kind: ActivityKind
    summary: str = ""
    actor: str = ""
    body: str = ""
    url: str = ""
    review_state: str = ""
    database_id: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, ActivityKind):
            raise TypeError("TimelineEntry.kind must be an ActivityKind.")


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
class SnapshotChange:
    kind: ActivityKind
    summary: str

    def __post_init__(self) -> None:
        if not isinstance(self.kind, ActivityKind):
            raise TypeError("SnapshotChange.kind must be an ActivityKind.")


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
        timeline: tuple[TimelineEntry, ...],
    ) -> tuple[SnapshotChange, ...]:
        changes: list[SnapshotChange] = []
        has_commit = any(entry.kind is ActivityKind.COMMIT for entry in timeline)
        if self.head_oid and previous.head_oid != self.head_oid and not has_commit:
            changes.append(
                SnapshotChange(
                    ActivityKind.COMMIT,
                    "Pull request head changed; commit details unavailable",
                )
            )
        if self.checks is not CheckState.UNKNOWN and (
            previous.checks != self.checks
            or (
                bool(self.head_oid)
                and previous.head_oid != self.head_oid
                and self.checks in {CheckState.FAILURE, CheckState.ERROR}
            )
        ):
            changes.append(
                SnapshotChange(
                    ActivityKind.CHECKS,
                    f"Checks: {previous.checks} → {self.checks}",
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
                SnapshotChange(
                    ActivityKind.MERGEABILITY,
                    f"Merge state: {self.mergeable}, {self.merge_state}",
                )
            )

        transition = {
            PullRequestStatus.CLOSED: (ActivityKind.CLOSED, "closed"),
            PullRequestStatus.MERGED: (ActivityKind.MERGED, "merged"),
        }.get(self.status)
        if (
            self.status is PullRequestStatus.OPEN
            and previous.status is PullRequestStatus.CLOSED
        ):
            transition = (ActivityKind.REOPENED, "reopened")
        if (
            transition is not None
            and previous.status is not self.status
            and not any(entry.kind is transition[0] for entry in timeline)
        ):
            kind, verb = transition
            changes.append(SnapshotChange(kind, f"Pull request {verb}"))
        return tuple(changes)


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
class ActivityEvent:
    pr: PullRequestRef
    snapshot: PullRequestSnapshot
    kind: ActivityKind
    text: str = ""
    actor: str = ""
    actionable: bool = False
    body: str = ""
    signed: bool = False
    comment_id: int | None = None
    in_reply_to_id: int | None = None
    review_id: int | None = None
    path: str = ""
    line: int | None = None
    diff_hunk: str = ""
    comment_url: str = ""
    review_state: str = ""
    failed_checks: tuple[CheckFailure, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.kind, ActivityKind):
            raise TypeError("ActivityEvent.kind must be an ActivityKind.")

    def for_reviewers(self, reviewers: frozenset[str]) -> Self:
        """Mark the event actionable when it is a reviewer's request.

        Claude posts with the reviewer's token, so its own comments carry the
        reviewer's login; the Claude Code signature tells them apart.
        """
        is_non_actionable_review = self.kind is ActivityKind.REVIEW and (
            self.review_state == "DISMISSED"
            or (self.review_state == "APPROVED" and not self.body.strip())
        )
        signed = self.signed or has_agent_signature(self.body)
        actionable = (
            self.kind in _REQUEST_KINDS
            and self.actor.lower() in reviewers
            and not is_non_actionable_review
            and not signed
        )
        return dataclasses.replace(self, actionable=actionable)

    @property
    def summary(self) -> str:
        if self.kind is ActivityKind.REVIEW:
            raw = (
                f"{self.review_state}: {self.body}"
                if self.review_state and self.body.strip()
                else self.review_state or self.body or self.text
            )
        else:
            raw = self.body or self.text
        summary = " ".join(raw.split())
        return summary if len(summary) <= 180 else summary[:179] + "…"

    @classmethod
    def from_timeline(
        cls,
        pr: PullRequestRef,
        snapshot: PullRequestSnapshot,
        entry: TimelineEntry,
    ) -> Self:
        if entry.kind in {ActivityKind.COMMENT, ActivityKind.REVIEW}:
            signed = has_agent_signature(entry.body)
            body = bound_body(entry.body) if entry.body.strip() else ""
        else:
            signed = False
            body = ""
        return cls(
            pr,
            snapshot,
            entry.kind,
            text=entry.summary,
            actor=entry.actor,
            body=body,
            signed=signed,
            comment_id=(
                entry.database_id if entry.kind is ActivityKind.COMMENT else None
            ),
            review_id=(
                entry.database_id if entry.kind is ActivityKind.REVIEW else None
            ),
            comment_url=entry.url,
            review_state=entry.review_state,
        )

    @classmethod
    def from_change(
        cls,
        pr: PullRequestRef,
        snapshot: PullRequestSnapshot,
        change: SnapshotChange,
        *,
        failed_checks: tuple[CheckFailure, ...] = (),
    ) -> Self:
        return cls(
            pr,
            snapshot,
            change.kind,
            text=change.summary,
            failed_checks=failed_checks if change.kind is ActivityKind.CHECKS else (),
        )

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
            ActivityKind.THREAD_COMMENT,
            actor=comment.actor,
            body=bound_body(comment.body) if comment.body.strip() else "",
            signed=has_agent_signature(comment.body),
            comment_id=comment.comment_id,
            in_reply_to_id=comment.in_reply_to_id,
            review_id=comment.review_id,
            path=comment.path,
            line=comment.line,
            diff_hunk=bound_diff_hunk(comment.diff_hunk) if comment.diff_hunk else "",
            comment_url=comment.url,
        )

    @property
    def header(self) -> str:
        return f"{self.pr}: {self.snapshot.title}"

    @property
    def title(self) -> str:
        return self.snapshot.title

    @property
    def url(self) -> str:
        return self.snapshot.url

    @property
    def detail(self) -> str:
        detail = f"{self.kind}: {self.summary}"
        return f"{detail} (by {self.actor})" if self.actor else detail

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "pr": str(self.pr),
            "url": self.snapshot.url,
            "title": self.snapshot.title,
            "kind": self.kind,
            "summary": self.summary,
            "actor": self.actor,
            "actionable": self.actionable,
        }
        if self.body.strip():
            result["body"] = bound_body(self.body)
        if self.comment_id is not None:
            result["comment_id"] = self.comment_id
        if self.in_reply_to_id is not None:
            result["in_reply_to_id"] = self.in_reply_to_id
        if self.review_id is not None:
            result["review_id"] = self.review_id
        if self.path:
            result["path"] = self.path
        if self.line is not None:
            result["line"] = self.line
        if self.diff_hunk:
            result["diff_hunk"] = self.diff_hunk
        if self.comment_url:
            result["comment_url"] = self.comment_url
        if self.review_state:
            result["review_state"] = self.review_state
        if self.failed_checks:
            result["failed_checks"] = [check.as_dict() for check in self.failed_checks]
        return result


@dataclasses.dataclass(frozen=True, slots=True)
class PollResult:
    snapshot: PullRequestSnapshot
    timeline_cursor: str | None
    review_cursor: datetime.datetime
    timeline_entries: tuple[TimelineEntry, ...]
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
                ActivityEvent.from_change(
                    self.pr,
                    reconciled,
                    change,
                    failed_checks=result.failed_checks,
                )
                for change in reconciled.changes_from(self.snapshot, timeline)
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
            f"{'; '.join(event.detail for event in self.events)}\n"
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


MAX_BODY_CHARS = 8_000
_BODY_TRUNCATED = "\n… [truncated]"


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


CLAUDE_SIGNATURE = "Generated with [Claude Code]"
_REQUEST_KINDS = frozenset(
    {ActivityKind.REVIEW, ActivityKind.COMMENT, ActivityKind.THREAD_COMMENT}
)
_SESSION_ID = re.compile(r"[\w-]{1,128}", re.ASCII)
_SLUG = re.compile(r"[A-Za-z0-9_.-]+")
_PR_URL = re.compile(
    r"^https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/([1-9]\d*)"
    r"(?:/(?:files|commits(?:/[0-9a-fA-F]+)?|checks))?/?(?:\?[^#]*)?(?:#.*)?$"
)
_PR_REF = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#([1-9]\d*)$")
