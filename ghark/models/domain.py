"""Pull request references, snapshots, polls, and watch state transitions."""

from __future__ import annotations

import dataclasses
import datetime
import enum
import re
from collections.abc import Iterable
from typing import Any, Self, TypeVar

from .details import (
    ActivityDetail,
    CheckFailure,
    ChecksDetail,
    CommitDetail,
    LifecycleDetail,
    MergeabilityDetail,
    ThreadCommentDetail,
    TimelineDetail,
)
from .primitives import (
    DEFAULT_GITHUB_HOST,
    DEFAULT_WAKE_TRIGGERS,
    ActivityKind,
    CheckState,
    Mergeability,
    MergeState,
    PullRequestStatus,
    WakeTrigger,
    normalize_reviewers,
    validate_github_host,
)

__all__ = [
    "ActivityEvent",
    "AuthoredPullRequest",
    "PendingBatch",
    "PollResult",
    "PullRequestRef",
    "PullRequestSnapshot",
    "WatchCursors",
    "WatchPolicy",
    "WatchState",
]


# --- Pull request identity & snapshots ----------------------------------------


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
class AuthoredPullRequest:
    """An open pull request by the token's owner, with its head branch name."""

    pr: PullRequestRef
    head_branch: str


@dataclasses.dataclass(frozen=True, slots=True)
class PollResult:
    snapshot: PullRequestSnapshot
    timeline_cursor: str | None
    review_cursor: datetime.datetime
    timeline_entries: tuple[TimelineDetail, ...]
    review_comments: tuple[ThreadCommentDetail, ...]
    failed_checks: tuple[CheckFailure, ...] = ()
    updated_at: str = ""


# --- Event envelopes & batches ------------------------------------------------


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


# --- Watch state, cursors, & per-PR policy ------------------------------------


@dataclasses.dataclass(frozen=True, slots=True)
class WatchCursors:
    """Pagination, clock, and deduplication cursors for one watched PR."""

    timeline: str | None
    review: datetime.datetime
    subscribed_at: datetime.datetime
    updated_at: str = ""
    seen_comment_ids: frozenset[int] = frozenset()
    #: Reviews unsubmitted at subscription. Their comments predate the
    #: subscription but are new to the session once the review is submitted.
    pending_review_ids: frozenset[int] = frozenset()
    #: ``(comment_id, updated_at_utc)`` pairs already reported as comment edits.
    seen_comment_edits: frozenset[tuple[int, datetime.datetime]] = frozenset()

    def __post_init__(self) -> None:
        if self.review.utcoffset() is None or self.subscribed_at.utcoffset() is None:
            raise ValueError("Watch times must include a timezone.")
        if self.review < self.subscribed_at:
            raise ValueError("Review cursor cannot predate the subscription.")
        if self.seen_comment_edits:
            object.__setattr__(
                self,
                "seen_comment_edits",
                _normalize_comment_edits(self.seen_comment_edits),
            )


@dataclasses.dataclass(frozen=True, slots=True)
class WatchPolicy:
    """Per-PR overrides for wake triggers and actionable reviewers."""

    #: Per-PR wake trigger override; ``None`` inherits the session default.
    wake_on: frozenset[WakeTrigger] | None = None
    #: Per-PR reviewer override; ``None`` inherits the session default.
    reviewers: frozenset[str] | None = None

    def __post_init__(self) -> None:
        if self.reviewers is not None:
            object.__setattr__(self, "reviewers", normalize_reviewers(self.reviewers))

    def effective_reviewers(self, default: frozenset[str]) -> frozenset[str]:
        return self.reviewers if self.reviewers is not None else default

    def effective_wake_on(
        self, default: frozenset[WakeTrigger] | None
    ) -> frozenset[WakeTrigger]:
        if self.wake_on is not None:
            return self.wake_on
        return DEFAULT_WAKE_TRIGGERS if default is None else default


@dataclasses.dataclass(frozen=True, slots=True)
class WatchState:
    pr: PullRequestRef
    snapshot: PullRequestSnapshot
    cursors: WatchCursors
    policy: WatchPolicy = WatchPolicy()
    #: Last ``head_oid`` that emitted a ``ci_failure`` wake for this watch.
    woken_ci_failure_oid: str = ""
    #: Last ``head_oid`` that emitted a ``conflict`` wake for this watch.
    woken_conflict_oid: str = ""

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
            cursors=WatchCursors(
                timeline=timeline_cursor,
                review=review_cursor,
                subscribed_at=review_cursor,
                updated_at=updated_at,
                pending_review_ids=pending_review_ids,
            ),
            policy=WatchPolicy(wake_on=wake_on, reviewers=reviewers),
        )

    def apply_poll(
        self,
        result: PollResult,
        reviewers: frozenset[str],
        wake_on: frozenset[WakeTrigger] | None = None,
    ) -> tuple[Self, tuple[ActivityEvent, ...]]:
        """Compute events and the next watch state in a single pass."""
        reconciled = result.snapshot.reconcile_with(self.snapshot)
        effective_reviewers = self.policy.effective_reviewers(reviewers)
        effective_wake = self.policy.effective_wake_on(wake_on)
        comments, seen_ids, seen_edits = self._process_comments(
            result.review_comments,
            track_edits=WakeTrigger.COMMENT_EDITED in effective_wake,
        )
        events = self._build_events(
            reconciled, result, comments, effective_reviewers, effective_wake
        )
        next_watch = self._advance(reconciled, result, events, seen_ids, seen_edits)
        return next_watch, events

    def as_dict(self) -> dict[str, str]:
        return {
            "pr": str(self.pr),
            "title": self.snapshot.title,
            "url": self.snapshot.url,
        }

    def _build_events(
        self,
        reconciled: PullRequestSnapshot,
        result: PollResult,
        comments: list[ThreadCommentDetail],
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
        events = [
            *(ActivityEvent.from_timeline(self.pr, reconciled, e) for e in timeline),
            *(ActivityEvent(self.pr, reconciled, change) for change in changes),
            *(ActivityEvent(self.pr, reconciled, comment) for comment in comments),
        ]
        return tuple(
            event.for_reviewers(reviewers, wake_on, suppressed=suppressed)
            for event in events
        )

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

    def _process_comments(
        self,
        comments: tuple[ThreadCommentDetail, ...],
        *,
        track_edits: bool,
    ) -> tuple[
        list[ThreadCommentDetail],
        frozenset[int],
        frozenset[tuple[int, datetime.datetime]],
    ]:
        details: list[ThreadCommentDetail] = []
        seen_ids = set(self.cursors.seen_comment_ids)
        latest_edits = dict(self.cursors.seen_comment_edits) if track_edits else {}
        for comment in comments:
            is_new = comment.comment_id not in seen_ids and self._is_eligible_comment(
                comment
            )
            seen_ids.add(comment.comment_id)
            if is_new:
                details.append(comment.bounded())
            recorded = track_edits and self._record_comment_edit(comment, latest_edits)
            if recorded and not is_new:
                details.append(dataclasses.replace(comment, edited=True).bounded())
        next_edits = (
            frozenset(latest_edits.items())
            if track_edits
            else self.cursors.seen_comment_edits
        )
        return details, frozenset(seen_ids), next_edits

    def _is_eligible_comment(self, comment: ThreadCommentDetail) -> bool:
        return (
            comment.created_at is not None
            and comment.created_at >= self.cursors.subscribed_at
        ) or comment.review_id in self.cursors.pending_review_ids

    def _record_comment_edit(
        self,
        comment: ThreadCommentDetail,
        latest_edits: dict[int, datetime.datetime],
    ) -> bool:
        """Record a newer qualifying edit timestamp and return whether it advanced."""
        edited_at = comment.updated_at
        if (
            edited_at is None
            or comment.created_at is None
            or edited_at < self.cursors.subscribed_at
            or edited_at <= comment.created_at
        ):
            return False
        utc_at = edited_at.astimezone(datetime.UTC)
        prev = latest_edits.get(comment.comment_id)
        if prev is not None and utc_at <= prev:
            return False
        latest_edits[comment.comment_id] = utc_at
        return True

    def _advance(
        self,
        reconciled: PullRequestSnapshot,
        result: PollResult,
        events: tuple[ActivityEvent, ...],
        seen_ids: frozenset[int],
        seen_edits: frozenset[tuple[int, datetime.datetime]],
    ) -> Self:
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
        next_cursors = dataclasses.replace(
            self.cursors,
            timeline=result.timeline_cursor,
            review=result.review_cursor,
            updated_at=result.updated_at or self.cursors.updated_at,
            seen_comment_ids=seen_ids,
            seen_comment_edits=seen_edits,
        )
        return dataclasses.replace(
            self,
            snapshot=reconciled,
            cursors=next_cursors,
            woken_ci_failure_oid=woken_ci,
            woken_conflict_oid=woken_conflict,
        )


# --- Internal helpers & patterns ----------------------------------------------

_EnumT = TypeVar("_EnumT", bound=enum.StrEnum)


def _normalize_comment_edits(
    edits: Iterable[tuple[int, datetime.datetime]],
) -> frozenset[tuple[int, datetime.datetime]]:
    latest: dict[int, datetime.datetime] = {}
    for comment_id, edited_at in edits:
        if type(comment_id) is not int or comment_id < 1:
            raise ValueError("Seen comment edit ID must be positive.")
        if edited_at.utcoffset() is None:
            raise ValueError("Seen comment edit time must include a timezone.")
        try:
            utc_at = edited_at.astimezone(datetime.UTC)
        except OverflowError as exc:
            raise ValueError("Seen comment edit time is out of UTC range.") from exc
        prev = latest.get(comment_id)
        if prev is None or utc_at > prev:
            latest[comment_id] = utc_at
    return frozenset(latest.items())


def _keep_known(current: _EnumT, previous: _EnumT, unknown: _EnumT) -> _EnumT:
    return previous if current is unknown and previous is not unknown else current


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


_SLUG = re.compile(r"[A-Za-z0-9_.-]+")
_PR_URL = re.compile(
    r"^https?://([^/?#]+)/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/([1-9]\d*)"
    r"(?:/(?:files|commits(?:/[0-9a-fA-F]+)?|checks))?/?(?:\?[^#]*)?(?:#.*)?$"
)
_PR_REF = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#([1-9]\d*)$")
