"""Domain records and their pure behavior."""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import enum
import re
import socket
from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import Any, ClassVar, Self, TypeAlias, TypeVar

__all__ = [
    "AGENT_MARKER",
    "CLAUDE_SIGNATURE",
    "DEFAULT_GITHUB_HOST",
    "DEFAULT_WAKE_TRIGGERS",
    "MAX_BODY_CHARS",
    "ActivityDetail",
    "ActivityEvent",
    "ActivityKind",
    "AuthoredPullRequest",
    "ChannelMessage",
    "CheckFailure",
    "CheckState",
    "ChecksDetail",
    "CommentDetail",
    "CommitDetail",
    "LabeledDetail",
    "LifecycleDetail",
    "MergeState",
    "Mergeability",
    "MergeabilityDetail",
    "PendingBatch",
    "PollResult",
    "PullRequestRef",
    "PullRequestSnapshot",
    "PullRequestStatus",
    "ReadyForReviewDetail",
    "ReviewDetail",
    "ReviewRequestedDetail",
    "ReviewState",
    "ThreadCommentDetail",
    "TimelineDetail",
    "WakeTrigger",
    "WatchState",
    "bound_body",
    "bound_diff_hunk",
    "coerce_enum",
    "contains_agent_signature",
    "has_agent_signature",
    "is_valid_session_id",
    "normalize_reviewers",
    "parse_utc_iso",
    "parse_wake_triggers",
    "validate_github_host",
    "validate_session_id",
]


# --- Core domain records ------------------------------------------------------

DEFAULT_GITHUB_HOST = "github.com"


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
    def from_input(cls, value: str, *, host: str = DEFAULT_GITHUB_HOST) -> Self:
        expected_host = validate_github_host(host)
        text = value.strip()
        if match := _PR_REF.fullmatch(text):
            owner, repo, number = match.groups()
            return cls(owner, repo, int(number))
        if match := _PR_URL.fullmatch(text):
            url_host, owner, repo, number = match.groups()
            if url_host.lower() == expected_host:
                return cls(owner, repo, int(number))
            raise ValueError(
                f"PR URL host {url_host!r} does not match configured GitHub host "
                f"{expected_host!r}."
            )
        if expected_host == DEFAULT_GITHUB_HOST:
            raise ValueError("Use a GitHub PR URL or OWNER/REPO#NUMBER.")
        raise ValueError(f"Use a {expected_host} PR URL or OWNER/REPO#NUMBER.")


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

    @property
    def is_failing_checks(self) -> bool:
        return self.checks in {CheckState.FAILURE, CheckState.ERROR}

    @property
    def is_conflicting(self) -> bool:
        return (
            self.mergeable is Mergeability.CONFLICTING
            or self.merge_state is MergeState.DIRTY
        )

    def reconcile_with(self, previous: Self) -> Self:
        """Carry forward known check and mergeability states across UNKNOWN."""
        same_head = not self.head_oid or self.head_oid == previous.head_oid
        checks = (
            _keep_known(self.checks, previous.checks, CheckState.UNKNOWN)
            if same_head
            else self.checks
        )
        keep_merge = same_head or not previous.is_conflicting
        mergeable = (
            _keep_known(self.mergeable, previous.mergeable, Mergeability.UNKNOWN)
            if keep_merge
            else self.mergeable
        )
        merge_state = (
            _keep_known(self.merge_state, previous.merge_state, MergeState.UNKNOWN)
            if keep_merge
            else self.merge_state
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

        failed_on_new_head = head_changed and self.is_failing_checks
        if self.checks is not CheckState.UNKNOWN and (
            previous.checks != self.checks or failed_on_new_head
        ):
            changes.append(
                ChecksDetail(previous.checks, self.checks, failed_checks=failed_checks)
            )

        mergeable_changed = (
            self.mergeable is not Mergeability.UNKNOWN
            and self.mergeable != previous.mergeable
        )
        merge_state_changed = (
            self.merge_state is not MergeState.UNKNOWN
            and self.merge_state != previous.merge_state
        )
        conflicting_on_new_head = head_changed and self.is_conflicting
        if mergeable_changed or merge_state_changed or conflicting_on_new_head:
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
    #: Per-PR wake trigger override; ``None`` inherits the session default.
    wake_on: frozenset[WakeTrigger] | None = None
    #: Per-PR reviewer override; ``None`` inherits the session default.
    reviewers: frozenset[str] | None = None
    #: Last ``head_oid`` that emitted a ``ci_failure`` wake for this watch.
    woken_ci_failure_oid: str = ""
    #: Last ``head_oid`` that emitted a ``conflict`` wake for this watch.
    woken_conflict_oid: str = ""
    #: ``(comment_id, updated_at_iso)`` pairs already reported as comment edits.
    seen_comment_edits: frozenset[tuple[int, str]] = frozenset()

    def __post_init__(self) -> None:
        if any(t.utcoffset() is None for t in (self.review_cursor, self.subscribed_at)):
            raise ValueError("Watch times must include a timezone.")
        if self.review_cursor < self.subscribed_at:
            raise ValueError("Review cursor cannot predate the subscription.")
        if self.reviewers is not None:
            object.__setattr__(self, "reviewers", normalize_reviewers(self.reviewers))

    @classmethod
    def initial(
        cls,
        pr: PullRequestRef,
        snapshot: PullRequestSnapshot,
        timeline_cursor: str | None,
        review_cursor: datetime.datetime,
        *,
        pending_review_ids: frozenset[int] = frozenset(),
        updated_at: str = "",
        wake_on: frozenset[WakeTrigger] | None = None,
        reviewers: frozenset[str] | None = None,
    ) -> Self:
        return cls(
            pr=pr,
            snapshot=snapshot,
            timeline_cursor=timeline_cursor,
            review_cursor=review_cursor,
            subscribed_at=review_cursor,
            pending_review_ids=pending_review_ids,
            updated_at=updated_at,
            wake_on=wake_on,
            reviewers=reviewers,
        )

    def apply_poll(
        self,
        result: PollResult,
        reviewers: frozenset[str],
        wake_on: frozenset[WakeTrigger] | None = None,
    ) -> tuple[Self, tuple[ActivityEvent, ...]]:
        """Compute events and the next watch state in a single pass."""
        reconciled = result.snapshot.reconcile_with(self.snapshot)
        effective_reviewers = (
            self.reviewers if self.reviewers is not None else reviewers
        )
        effective_wake = self._effective_wake_on(wake_on)
        events = self._build_events(
            reconciled, result, effective_reviewers, effective_wake
        )
        next_watch = self._advance(reconciled, result, events, effective_wake)
        return next_watch, events

    def events_from(
        self,
        result: PollResult,
        reviewers: frozenset[str],
        wake_on: frozenset[WakeTrigger] | None = None,
    ) -> Iterator[ActivityEvent]:
        _, events = self.apply_poll(result, reviewers, wake_on)
        return iter(events)

    def after_poll(
        self,
        result: PollResult,
        wake_on: frozenset[WakeTrigger] | None = None,
    ) -> Self:
        next_watch, _ = self.apply_poll(result, frozenset(), wake_on)
        return next_watch

    def _build_events(
        self,
        reconciled: PullRequestSnapshot,
        result: PollResult,
        reviewers: frozenset[str],
        wake_on: frozenset[WakeTrigger],
    ) -> tuple[ActivityEvent, ...]:
        suppressed = self._suppressed_triggers(reconciled)
        timeline = result.timeline_entries
        if reconciled.status is PullRequestStatus.MERGED:
            timeline = tuple(e for e in timeline if e.kind is not ActivityKind.CLOSED)

        changes = reconciled.changes_from(
            self.snapshot, timeline, failed_checks=result.failed_checks
        )
        comments = self._comment_details(result.review_comments, wake_on)
        events = [
            *(ActivityEvent.from_timeline(self.pr, reconciled, e) for e in timeline),
            *(ActivityEvent(self.pr, reconciled, change) for change in changes),
            *(ActivityEvent(self.pr, reconciled, comment) for comment in comments),
        ]
        return tuple(
            event.for_reviewers(reviewers, wake_on, suppressed=suppressed)
            for event in events
        )

    def _effective_wake_on(
        self, wake_on: frozenset[WakeTrigger] | None
    ) -> frozenset[WakeTrigger]:
        if self.wake_on is not None:
            return self.wake_on
        return DEFAULT_WAKE_TRIGGERS if wake_on is None else wake_on

    def _suppressed_triggers(
        self, reconciled: PullRequestSnapshot
    ) -> frozenset[WakeTrigger]:
        head = reconciled.head_oid
        if not head:
            return frozenset()
        suppressed: set[WakeTrigger] = set()
        if head == self.woken_ci_failure_oid:
            suppressed.add(WakeTrigger.CI_FAILURE)
        if head == self.woken_conflict_oid:
            suppressed.add(WakeTrigger.CONFLICT)
        return frozenset(suppressed)

    def _comment_details(
        self,
        comments: tuple[ThreadCommentDetail, ...],
        wake_on: frozenset[WakeTrigger],
    ) -> list[ThreadCommentDetail]:
        details: list[ThreadCommentDetail] = []
        track_edits = WakeTrigger.COMMENT_EDITED in wake_on
        latest_edits = (
            _latest_edits_by_id(self.seen_comment_edits) if track_edits else {}
        )
        for comment in comments:
            if self._is_new_review_comment(comment):
                details.append(comment.bounded())
            elif track_edits and self._is_new_comment_edit(comment, latest_edits):
                details.append(dataclasses.replace(comment, edited=True).bounded())
        return details

    def _is_new_review_comment(self, comment: ThreadCommentDetail) -> bool:
        if comment.comment_id in self.seen_comment_ids:
            return False
        return (
            comment.created_at is not None and comment.created_at >= self.subscribed_at
        ) or comment.review_id in self.pending_review_ids

    def _is_new_comment_edit(
        self, comment: ThreadCommentDetail, latest_edits: Mapping[int, str]
    ) -> bool:
        if comment.updated_at is None or comment.updated_at < self.subscribed_at:
            return False
        if (key := _comment_edit_key(comment)) is None:
            return False
        comment_id, edit_iso = key
        return _is_newer_edit_iso(edit_iso, latest_edits.get(comment_id))

    def _advance(
        self,
        reconciled: PullRequestSnapshot,
        result: PollResult,
        events: tuple[ActivityEvent, ...],
        wake_on: frozenset[WakeTrigger],
    ) -> Self:
        seen = self.seen_comment_ids.union(c.comment_id for c in result.review_comments)
        seen_edits = self._next_seen_edits(result.review_comments, wake_on)
        head = reconciled.head_oid
        triggered = frozenset().union(*(event.wake_triggers for event in events))
        woken_ci = (
            head
            if head and WakeTrigger.CI_FAILURE in triggered
            else self.woken_ci_failure_oid
        )
        woken_conflict = (
            head
            if head and WakeTrigger.CONFLICT in triggered
            else self.woken_conflict_oid
        )
        return dataclasses.replace(
            self,
            snapshot=reconciled,
            timeline_cursor=result.timeline_cursor,
            review_cursor=result.review_cursor,
            seen_comment_ids=seen,
            seen_comment_edits=seen_edits,
            woken_ci_failure_oid=woken_ci,
            woken_conflict_oid=woken_conflict,
            updated_at=result.updated_at or self.updated_at,
        )

    def _next_seen_edits(
        self,
        comments: tuple[ThreadCommentDetail, ...],
        wake_on: frozenset[WakeTrigger],
    ) -> frozenset[tuple[int, str]]:
        if WakeTrigger.COMMENT_EDITED not in wake_on:
            return self.seen_comment_edits
        latest = _latest_edits_by_id(self.seen_comment_edits)
        for comment in comments:
            if comment.updated_at is None or comment.updated_at < self.subscribed_at:
                continue
            if (key := _comment_edit_key(comment)) is None:
                continue
            comment_id, edit_iso = key
            if _is_newer_edit_iso(edit_iso, latest.get(comment_id)):
                latest[comment_id] = edit_iso
        return frozenset(latest.items())

    def as_dict(self) -> dict[str, str]:
        return {
            "pr": str(self.pr),
            "title": self.snapshot.title,
            "url": self.snapshot.url,
        }


@dataclasses.dataclass(frozen=True, slots=True)
class PollResult:
    snapshot: PullRequestSnapshot
    timeline_cursor: str | None
    review_cursor: datetime.datetime
    timeline_entries: tuple[TimelineDetail, ...]
    review_comments: tuple[ThreadCommentDetail, ...]
    failed_checks: tuple[CheckFailure, ...] = ()
    updated_at: str = ""


@dataclasses.dataclass(frozen=True, slots=True)
class ActivityEvent:
    pr: PullRequestRef
    snapshot: PullRequestSnapshot
    detail: ActivityDetail
    actionable: bool = False
    wake_triggers: frozenset[WakeTrigger] = frozenset()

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

    def for_reviewers(
        self,
        reviewers: frozenset[str],
        wake_on: frozenset[WakeTrigger] | None = None,
        *,
        suppressed: frozenset[WakeTrigger] = frozenset(),
    ) -> Self:
        """Mark the event actionable and attach enabled wake triggers."""
        effective_wake = DEFAULT_WAKE_TRIGGERS if wake_on is None else wake_on
        actionable = self.detail.is_actionable(reviewers)
        triggers = (
            self.detail.matching_triggers(actionable=actionable) & effective_wake
        ) - suppressed
        return dataclasses.replace(self, actionable=actionable, wake_triggers=triggers)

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


# --- Enums --------------------------------------------------------------------


class WakeTrigger(enum.StrEnum):
    REVIEW = "review"
    MERGED = "merged"
    CLOSED = "closed"
    CI_FAILURE = "ci_failure"
    CONFLICT = "conflict"
    APPROVED = "approved"
    CI_SUCCESS = "ci_success"
    BEHIND = "behind"
    REOPENED = "reopened"
    REVIEW_REQUESTED = "review_requested"
    READY_FOR_REVIEW = "ready_for_review"
    LABELED = "labeled"
    COMMENT_EDITED = "comment_edited"


DEFAULT_WAKE_TRIGGERS: frozenset[WakeTrigger] = frozenset(
    {
        WakeTrigger.REVIEW,
        WakeTrigger.MERGED,
        WakeTrigger.CLOSED,
        WakeTrigger.CI_FAILURE,
        WakeTrigger.CONFLICT,
    }
)


class ActivityKind(enum.StrEnum):
    COMMIT = "commit"
    REVIEW = "review"
    COMMENT = "comment"
    THREAD_COMMENT = "thread_comment"
    COMMENT_EDITED = "comment_edited"
    CHECKS = "checks"
    MERGEABILITY = "mergeability"
    CLOSED = "closed"
    MERGED = "merged"
    REOPENED = "reopened"
    REVIEW_REQUESTED = "review_requested"
    READY_FOR_REVIEW = "ready_for_review"
    LABELED = "labeled"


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

    def matching_triggers(self, *, actionable: bool) -> frozenset[WakeTrigger]:
        return frozenset()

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

    def matching_triggers(self, *, actionable: bool) -> frozenset[WakeTrigger]:
        return frozenset({WakeTrigger.REVIEW}) if actionable else frozenset()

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

    def matching_triggers(self, *, actionable: bool) -> frozenset[WakeTrigger]:
        triggers: set[WakeTrigger] = set()
        if actionable:
            triggers.add(WakeTrigger.REVIEW)
        if self.state is ReviewState.APPROVED and not (
            self.signed or has_agent_signature(self.body)
        ):
            triggers.add(WakeTrigger.APPROVED)
        return frozenset(triggers)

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
class ThreadCommentDetail(_BodyDetail):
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
    created_at: datetime.datetime | None = None
    updated_at: datetime.datetime | None = None
    edited: bool = False

    def __post_init__(self) -> None:
        if type(self.comment_id) is not int or self.comment_id < 1:
            raise ValueError("Thread comment ID must be positive.")
        if self.created_at is not None and self.created_at.utcoffset() is None:
            raise ValueError("Review comment time must include a timezone.")
        if self.updated_at is not None and self.updated_at.utcoffset() is None:
            raise ValueError("Review comment update time must include a timezone.")

    @property
    def kind(self) -> ActivityKind:
        return (
            ActivityKind.COMMENT_EDITED if self.edited else ActivityKind.THREAD_COMMENT
        )

    def bounded(self) -> Self:
        return dataclasses.replace(
            self,
            body=bound_body(self.body) if self.body.strip() else "",
            signed=self.signed or has_agent_signature(self.body),
            diff_hunk=bound_diff_hunk(self.diff_hunk) if self.diff_hunk else "",
        )

    def is_actionable(self, reviewers: frozenset[str]) -> bool:
        return _is_reviewer_request(self.actor, self.body, self.signed, reviewers)

    def matching_triggers(self, *, actionable: bool) -> frozenset[WakeTrigger]:
        if not actionable:
            return frozenset()
        trigger = WakeTrigger.COMMENT_EDITED if self.edited else WakeTrigger.REVIEW
        return frozenset({trigger})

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

    def matching_triggers(self, *, actionable: bool) -> frozenset[WakeTrigger]:
        if self.current in {CheckState.FAILURE, CheckState.ERROR}:
            return frozenset({WakeTrigger.CI_FAILURE})
        if self.current is CheckState.SUCCESS:
            return frozenset({WakeTrigger.CI_SUCCESS})
        return frozenset()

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

    def matching_triggers(self, *, actionable: bool) -> frozenset[WakeTrigger]:
        if (
            self.mergeable is Mergeability.CONFLICTING
            or self.merge_state is MergeState.DIRTY
        ):
            return frozenset({WakeTrigger.CONFLICT})
        if self.merge_state is MergeState.BEHIND:
            return frozenset({WakeTrigger.BEHIND})
        return frozenset()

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

    def matching_triggers(self, *, actionable: bool) -> frozenset[WakeTrigger]:
        return frozenset({_LIFECYCLE_TRIGGERS[self.kind]})

    def summary_text(self) -> str:
        return f"Pull request {_LIFECYCLE_VERBS[self.kind]}"


@dataclasses.dataclass(frozen=True, slots=True)
class ReviewRequestedDetail(_Detail):
    kind: ClassVar[ActivityKind] = ActivityKind.REVIEW_REQUESTED
    actor: str = ""
    requested_reviewer: str = ""

    def matching_triggers(self, *, actionable: bool) -> frozenset[WakeTrigger]:
        return frozenset({WakeTrigger.REVIEW_REQUESTED})

    def summary_text(self) -> str:
        if self.requested_reviewer:
            return f"Review requested from {self.requested_reviewer}"
        return "Review requested"

    def wire_fields(self) -> dict[str, Any]:
        return {"requested_reviewer": self.requested_reviewer or None}


@dataclasses.dataclass(frozen=True, slots=True)
class ReadyForReviewDetail(_Detail):
    kind: ClassVar[ActivityKind] = ActivityKind.READY_FOR_REVIEW
    actor: str = ""

    def matching_triggers(self, *, actionable: bool) -> frozenset[WakeTrigger]:
        return frozenset({WakeTrigger.READY_FOR_REVIEW})

    def summary_text(self) -> str:
        return "Pull request marked ready for review"


@dataclasses.dataclass(frozen=True, slots=True)
class LabeledDetail(_Detail):
    kind: ClassVar[ActivityKind] = ActivityKind.LABELED
    label: str = ""
    actor: str = ""

    def matching_triggers(self, *, actionable: bool) -> frozenset[WakeTrigger]:
        return frozenset({WakeTrigger.LABELED})

    def summary_text(self) -> str:
        return (
            f"Labeled: {self.label}" if self.label.strip() else "Pull request labeled"
        )

    def wire_fields(self) -> dict[str, Any]:
        return {"label": self.label or None}


TimelineDetail: TypeAlias = (
    CommitDetail
    | CommentDetail
    | ReviewDetail
    | LifecycleDetail
    | ReviewRequestedDetail
    | ReadyForReviewDetail
    | LabeledDetail
)
ActivityDetail: TypeAlias = (
    CommitDetail
    | CommentDetail
    | ReviewDetail
    | ThreadCommentDetail
    | ChecksDetail
    | MergeabilityDetail
    | LifecycleDetail
    | ReviewRequestedDetail
    | ReadyForReviewDetail
    | LabeledDetail
)


# --- Shared pure utilities ----------------------------------------------------


AGENT_MARKER = "<!-- ghark:agent -->"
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


def parse_wake_triggers(
    raw: str | Sequence[str],
    *,
    base: frozenset[WakeTrigger] = DEFAULT_WAKE_TRIGGERS,
) -> frozenset[WakeTrigger]:
    """Parse explicit wake triggers or ``+``/``-`` deltas against ``base``."""
    tokens = _tokenize_wake_triggers(raw)
    if not tokens:
        return base
    deltas = [tok[0] in {"+", "-"} for tok in tokens]
    if any(deltas):
        if not all(deltas):
            raise ValueError(
                "Cannot mix explicit wake triggers with '+'/'-' modifiers."
            )
        return _apply_wake_deltas(tokens, base)
    if "none" in tokens:
        if set(tokens) != {"none"}:
            raise ValueError("'none' cannot be combined with other wake triggers.")
        return frozenset()
    return frozenset(_parse_wake_trigger(tok) for tok in tokens)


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
    """Whether an agent signature marker appears anywhere in ``text``."""
    lowered = text.lower()
    return any(marker in lowered for marker in _AGENT_SIGNATURES)


def has_agent_signature(text: str) -> bool:
    """Whether an agent signature marker is on the last non-empty, non-quoted line."""
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped or stripped.startswith(">"):
            continue
        return contains_agent_signature(stripped)
    return False


def validate_github_host(host: str) -> str:
    """Normalize and validate a GitHub hostname (e.g. ``github.com``)."""
    if not isinstance(host, str):
        raise ValueError("GitHub host must be a hostname string.")
    normalized = host.strip().lower()
    tld = normalized.rsplit(".", 1)[-1]
    valid_syntax = len(normalized) <= 253 and bool(_GITHUB_HOST.fullmatch(normalized))
    valid_tld = any("a" <= ch <= "z" for ch in tld)
    if not valid_syntax or not valid_tld or _is_ipv4_literal(normalized):
        raise ValueError(
            f"Invalid GitHub host {host!r}; expected a bare DNS hostname "
            f"such as {DEFAULT_GITHUB_HOST!r}."
        )
    return normalized


def is_valid_session_id(session: str) -> bool:
    """Whether ``session`` is a safe ASCII session identifier for state filenames."""
    return isinstance(session, str) and bool(_SESSION_ID.fullmatch(session))


def validate_session_id(session: str) -> str:
    """Return ``session`` if valid for state filenames, else raise ``ValueError``."""
    if not is_valid_session_id(session):
        raise ValueError(f"Invalid session ID: {session!r}")
    return session


# --- Internal helpers & constants ---------------------------------------------


def _tokenize_wake_triggers(raw: str | Sequence[str]) -> list[str]:
    parts = raw.split(",") if isinstance(raw, str) else raw
    tokens: list[str] = []
    for item in parts:
        if not isinstance(item, str):
            raise ValueError("Wake trigger entries must be strings.")
        if stripped := item.strip().lower():
            tokens.append(stripped)
    return tokens


def _apply_wake_deltas(
    tokens: Sequence[str], base: frozenset[WakeTrigger]
) -> frozenset[WakeTrigger]:
    selected = set(base)
    for tok in tokens:
        trigger = _parse_wake_trigger(tok[1:].strip())
        if tok[0] == "+":
            selected.add(trigger)
        else:
            selected.discard(trigger)
    return frozenset(selected)


def _parse_wake_trigger(name: str) -> WakeTrigger:
    try:
        return WakeTrigger(name)
    except ValueError as exc:
        valid = ", ".join(t.value for t in WakeTrigger)
        raise ValueError(
            f"Unknown wake trigger {name!r}; expected one of: {valid}, or 'none'."
        ) from exc


def _comment_edit_key(comment: ThreadCommentDetail) -> tuple[int, str] | None:
    if (
        comment.updated_at is None
        or comment.created_at is None
        or comment.updated_at <= comment.created_at
    ):
        return None
    iso = comment.updated_at.astimezone(datetime.UTC).isoformat().replace("+00:00", "Z")
    return (comment.comment_id, iso)


def _latest_edits_by_id(edits: Iterable[tuple[int, str]]) -> dict[int, str]:
    latest: dict[int, str] = {}
    for comment_id, edit_iso in edits:
        if _is_newer_edit_iso(edit_iso, latest.get(comment_id)):
            latest[comment_id] = edit_iso
    return latest


def _is_newer_edit_iso(edit_iso: str, prev_iso: str | None) -> bool:
    if prev_iso is None:
        return True
    if edit_iso == prev_iso:
        return False
    try:
        return parse_utc_iso(edit_iso) > parse_utc_iso(prev_iso)
    except ValueError:
        return edit_iso > prev_iso


def _is_ipv4_literal(host: str) -> bool:
    try:
        socket.inet_aton(host)
    except OSError:
        return False
    return True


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
_LIFECYCLE_TRIGGERS: dict[ActivityKind, WakeTrigger] = {
    ActivityKind.CLOSED: WakeTrigger.CLOSED,
    ActivityKind.MERGED: WakeTrigger.MERGED,
    ActivityKind.REOPENED: WakeTrigger.REOPENED,
}
_AGENT_SIGNATURES = (CLAUDE_SIGNATURE.lower(), AGENT_MARKER.lower())
_BODY_TRUNCATED = "\n… [truncated]"
_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_GITHUB_HOST = re.compile(rf"^{_DNS_LABEL}(?:\.{_DNS_LABEL})+$", re.ASCII)
_SESSION_ID = re.compile(r"[\w-]{1,128}", re.ASCII)
_SLUG = re.compile(r"[A-Za-z0-9_.-]+")
_PR_URL = re.compile(
    r"^https?://([^/?#]+)/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/([1-9]\d*)"
    r"(?:/(?:files|commits(?:/[0-9a-fA-F]+)?|checks))?/?(?:\?[^#]*)?(?:#.*)?$"
)
_PR_REF = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#([1-9]\d*)$")
