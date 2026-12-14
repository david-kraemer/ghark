"""Mutable state owned by one stdio MCP session."""

import collections
import dataclasses
from collections.abc import Iterable

from .models import (
    ActivityEvent,
    ActivityKind,
    Baseline,
    PendingBatch,
    PollResult,
    PullRequestRef,
    WatchState,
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
        self.reviewers = frozenset(
            reviewer.strip().lower() for reviewer in self.reviewers if reviewer.strip()
        )
        self._committed = dict(self._watches)
        self._pending = collections.deque(maxlen=self.max_pending)

    def subscribe(self, pr: PullRequestRef, baseline: Baseline) -> bool:
        if pr in self._watches:
            return False
        watch = baseline.watch(pr)
        self._watches[pr] = watch
        self._committed.setdefault(pr, watch)
        return True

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
        if not self.reviewers and reviewers:
            normalized = frozenset(
                reviewer.strip().lower() for reviewer in reviewers if reviewer.strip()
            )
            if normalized:
                self.reviewers = normalized

    def watch(self, pr: PullRequestRef) -> WatchState | None:
        return self._watches.get(pr)

    def subscriptions(self) -> tuple[WatchState, ...]:
        return tuple(sorted(self._watches.values(), key=lambda watch: str(watch.pr)))

    def committed_watches(self) -> tuple[WatchState, ...]:
        return tuple(sorted(self._committed.values(), key=lambda watch: str(watch.pr)))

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

        events = tuple(previous.events_from(result, self.reviewers))
        if result.snapshot.is_terminal:
            del self._watches[pr]
        else:
            self._watches[pr] = previous.after_poll(result)
        if events:
            self._enqueue(events)
        return events

    def review_requests(self) -> tuple[PullRequestRef, ...]:
        """The PRs with unread actionable events, in queue order."""
        prs = (event.pr for event in self._pending if event.actionable)
        return tuple(dict.fromkeys(prs))

    def pending_prs(self, kind: ActivityKind) -> tuple[PullRequestRef, ...]:
        """The PRs with unread events of this kind, in queue order."""
        prs = (event.pr for event in self._pending if event.kind is kind)
        return tuple(dict.fromkeys(prs))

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
