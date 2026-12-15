"""Mutable state owned by one stdio MCP session."""

import collections
import dataclasses
from collections.abc import Iterable

from .models import (
    DEFAULT_WAKE_TRIGGERS,
    ActivityEvent,
    PendingBatch,
    PollResult,
    PullRequestRef,
    PullRequestStatus,
    WakeTrigger,
    WatchPolicy,
    WatchState,
    normalize_reviewers,
)

__all__ = ["SessionState"]


@dataclasses.dataclass(slots=True)
class SessionState:
    """Own subscriptions and the bounded unread-event queue for one session.

    This is an aggregate, not a mapping. Its methods control subscription
    transitions and keep the event queue consistent with those transitions.
    """

    max_pending: int = 1_000
    #: Lowercase logins whose review activity Claude addresses unprompted.
    reviewers: frozenset[str] = frozenset()
    #: Session-default wake triggers (PR watches may override per watch).
    wake_on: frozenset[WakeTrigger] = DEFAULT_WAKE_TRIGGERS
    _watches: dict[PullRequestRef, WatchState] = dataclasses.field(default_factory=dict)
    _committed: dict[PullRequestRef, WatchState] = dataclasses.field(
        init=False, repr=False
    )
    _pending: collections.deque[ActivityEvent] = dataclasses.field(
        init=False, repr=False
    )
    _dropped: int = 0

    def __post_init__(self) -> None:
        if self.max_pending < 1:
            raise ValueError("max_pending must be at least 1.")
        self.reviewers = normalize_reviewers(self.reviewers)
        self._committed = dict(self._watches)
        self._pending = collections.deque(maxlen=self.max_pending)

    def subscribe(self, watch: WatchState) -> bool:
        if watch.pr in self._watches:
            return False
        self._watches[watch.pr] = watch
        self._committed.setdefault(watch.pr, watch)
        return True

    def configure(self, pr: PullRequestRef, policy: WatchPolicy) -> WatchState | None:
        """Update ``pr``'s watch policy without resetting cursors or commit state."""
        existing = self._watches.get(pr)
        if existing is None:
            return None
        updated = dataclasses.replace(existing, policy=policy)
        self._watches[pr] = updated
        if (committed := self._committed.get(pr)) is not None:
            self._committed[pr] = dataclasses.replace(committed, policy=policy)
        return updated

    def unsubscribe(self, pr: PullRequestRef) -> bool:
        if self._watches.pop(pr, None) is None:
            return False
        self._committed.pop(pr, None)
        return True

    def restore(
        self,
        watches: Iterable[WatchState],
        reviewers: frozenset[str] = frozenset(),
    ) -> int:
        """Restore persisted watches and fallback reviewers into this session."""
        restored = 0
        for watch in watches:
            if watch.pr in self._watches:
                continue
            self._watches[watch.pr] = watch
            self._committed[watch.pr] = watch
            restored += 1
        self.set_default_reviewers(reviewers)
        return restored

    def set_default_reviewers(self, reviewers: frozenset[str]) -> None:
        """Set default reviewers when none have been configured yet."""
        if (
            not self.reviewers
            and reviewers
            and (normalized := normalize_reviewers(reviewers))
        ):
            self.reviewers = normalized

    def watch(self, pr: PullRequestRef) -> WatchState | None:
        return self._watches.get(pr)

    def subscriptions(self) -> tuple[WatchState, ...]:
        return tuple(
            sorted(self._watches.values(), key=lambda watch: watch.pr.sort_key)
        )

    def committed_watches(self) -> tuple[WatchState, ...]:
        return tuple(
            sorted(self._committed.values(), key=lambda watch: watch.pr.sort_key)
        )

    def has_uncommitted_changes(self) -> bool:
        """Whether live watches differ from the last committed checkpoint."""
        return self._committed != self._watches

    def record_poll(
        self, previous: WatchState, result: PollResult
    ) -> tuple[ActivityEvent, ...]:
        pr = previous.pr
        # A poll may finish after the session has unsubscribed or replaced it.
        if self._watches.get(pr) is not previous:
            return ()

        next_watch, events = previous.apply_poll(result, self.reviewers, self.wake_on)
        effective_wake = previous.policy.effective_wake_on(self.wake_on)
        keep_closed = (
            result.snapshot.status is PullRequestStatus.CLOSED
            and WakeTrigger.REOPENED in effective_wake
        )
        if result.snapshot.is_terminal and not keep_closed:
            del self._watches[pr]
        else:
            self._watches[pr] = next_watch
        if events:
            self._enqueue(events)
        return events

    def pending_count(self) -> int:
        return len(self._pending)

    def dropped_count(self) -> int:
        return self._dropped

    def pending_triggers(self) -> dict[WakeTrigger, tuple[PullRequestRef, ...]]:
        """PRs with unread wake triggers, grouped by trigger in queue order."""
        grouped: dict[WakeTrigger, list[PullRequestRef]] = {}
        for event in self._pending:
            for trigger in sorted(event.wake_triggers):
                prs = grouped.setdefault(trigger, [])
                if event.pr not in prs:
                    prs.append(event.pr)
        return {trigger: tuple(prs) for trigger, prs in grouped.items()}

    def unread(self, events: Iterable[ActivityEvent]) -> tuple[ActivityEvent, ...]:
        """Return the events from ``events`` that remain in the unread queue."""
        pending = {id(event) for event in self._pending}
        return tuple(event for event in events if id(event) in pending)

    def flush_pending(self) -> PendingBatch:
        events = tuple(self._pending)
        self._pending.clear()
        dropped, self._dropped = self._dropped, 0
        self._committed = dict(self._watches)
        return PendingBatch(events, dropped)

    def _enqueue(self, events: tuple[ActivityEvent, ...]) -> None:
        overflow = max(
            0,
            len(self._pending) + len(events) - self.max_pending,
        )
        self._dropped += overflow
        self._pending.extend(events)
