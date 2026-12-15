"""Poll subscriptions and pass new activity to the session state and channel."""

from __future__ import annotations

import dataclasses
import datetime
import logging
import math
import pathlib
import random
import time
from collections.abc import Sequence
from typing import Any, Protocol

import anyio

from .channel import ClaudeChannel
from .gh import GitHubError
from .models import (
    ActivityEvent,
    PollResult,
    PullRequestRef,
    WatchState,
)
from .session import SessionState
from .wake import raise_flag

__all__ = ["BackoffPolicy", "PollSummary", "PullRequestPoller"]

logger = logging.getLogger("ghark")


class _PollClient(Protocol):
    async def viewer_login(self) -> str: ...

    async def observations(
        self, watches: Sequence[WatchState]
    ) -> dict[PullRequestRef, PollResult | Exception]: ...


@dataclasses.dataclass(frozen=True, slots=True)
class PollSummary:
    """Outcome summary returned by an explicit ``poll_now()`` pass."""

    polled_prs: int
    new_events: int
    pending_events: int
    next_delay_seconds: float
    rate_limited: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "polled_prs": self.polled_prs,
            "new_events": self.new_events,
            "pending_events": self.pending_events,
            "next_delay_seconds": self.next_delay_seconds,
            "rate_limited": self.rate_limited,
        }


@dataclasses.dataclass(slots=True)
class PullRequestPoller:
    """Coordinate API reads without owning subscription or queue state."""

    github: _PollClient
    state: SessionState
    channel: ClaudeChannel
    #: Claude Code session whose waiter to wake; ``None`` outside Claude Code.
    claude_session: str | None
    interval: float
    batch_window: float
    max_backoff: float = 300.0
    state_dir: pathlib.Path | None = None
    backoff: BackoffPolicy = dataclasses.field(init=False, repr=False)
    last_polled_at: datetime.datetime | None = dataclasses.field(
        default=None, init=False
    )
    _poll_lock: anyio.Lock = dataclasses.field(
        default_factory=anyio.Lock, init=False, repr=False
    )
    _send_lock: anyio.Lock = dataclasses.field(
        default_factory=anyio.Lock, init=False, repr=False
    )
    _undelivered: list[ActivityEvent] = dataclasses.field(
        default_factory=list, init=False, repr=False
    )
    _next_poll_at: float | None = dataclasses.field(
        default=None, init=False, repr=False
    )
    _wake_event: anyio.Event = dataclasses.field(
        default_factory=anyio.Event, init=False, repr=False
    )
    _coalesce_interrupt: anyio.Event | None = dataclasses.field(
        default=None, init=False, repr=False
    )

    def __post_init__(self) -> None:
        self.backoff = BackoffPolicy(self.interval, self.max_backoff)

    def wake_now(self) -> None:
        """Schedule the next background poll immediately."""
        self._schedule_next(0.0)

    async def run(self) -> None:
        if self._next_poll_at is None:
            initial_delay = 0.0 if self.state.subscriptions() else self.interval
            self._next_poll_at = _now() + initial_delay
        while True:
            self._wake_event = anyio.Event()
            remaining = self._next_poll_at - _now()
            if remaining > 0 and await self._wait_until_wake(remaining):
                continue
            await self.poll()

    async def poll(self) -> float:
        """Poll every watch once, coalesce bursts over ``batch_window``, then deliver.

        Nothing here may raise: an exception ends the server process.
        """
        coalesce_event: anyio.Event | None = None
        async with self._poll_lock:
            outcome = await self._poll_once()
            self._record_pass(outcome)
            if self._should_coalesce(outcome):
                coalesce_event = anyio.Event()
                self._coalesce_interrupt = coalesce_event
            else:
                delay = self._finish_outcome(outcome)
        if coalesce_event is not None:
            try:
                with anyio.move_on_after(self.batch_window):
                    await coalesce_event.wait()
            except BaseException:
                if self._coalesce_interrupt is coalesce_event:
                    self._coalesce_interrupt = None
                raise
            delay = await self._finish_coalesced_poll(outcome, coalesce_event)
        await self._flush_channel()
        return delay

    async def poll_now(self) -> PollSummary:
        """Immediately run a single non-coalesced poll pass across all watches."""
        async with self._poll_lock:
            targets = self.state.subscriptions()
            outcome = await self._poll_once(targets)
            self._record_pass(outcome)
            delay = self._finish_outcome(outcome)
            if self._coalesce_interrupt is not None:
                self._coalesce_interrupt.set()
            pending = self.state.pending_count()
        await self._flush_channel()
        return PollSummary(
            polled_prs=len(targets),
            new_events=len(outcome.events),
            pending_events=pending,
            next_delay_seconds=delay,
            rate_limited=outcome.had_rate_limit,
        )

    def status_dict(self) -> dict[str, Any]:
        return {
            "interval_seconds": self.interval,
            "batch_window_seconds": self.batch_window,
            "last_polled_at": (
                self.last_polled_at.isoformat()
                if self.last_polled_at is not None
                else None
            ),
            "backoff_remaining_seconds": self._backoff_remaining_seconds(),
            "backoff": self.backoff.status_dict(),
        }

    def _schedule_next(self, delay: float) -> None:
        self._next_poll_at = _now() + max(0.0, delay)
        self._wake_event.set()

    def _backoff_remaining_seconds(self) -> float:
        if self.backoff.consecutive_failures == 0 or self._next_poll_at is None:
            return 0.0
        return max(0.0, self._next_poll_at - _now())

    async def _wait_until_wake(self, remaining: float) -> bool:
        """Sleep up to ``remaining`` seconds; return ``True`` if woken early."""
        event = self._wake_event
        with anyio.move_on_after(remaining):
            await event.wait()
        return event.is_set()

    async def _finish_coalesced_poll(
        self, first: _PollOutcome, coalesce_event: anyio.Event
    ) -> float:
        async with self._poll_lock:
            if self._coalesce_interrupt is coalesce_event:
                self._coalesce_interrupt = None
            if coalesce_event.is_set():
                return (
                    self.backoff.last_delay
                    if self.backoff.last_delay is not None
                    else self.interval
                )
            more = await self._poll_followup_pass(first)
            if more is not None:
                self._record_pass(more)
                first = first.with_followup(more)
            return self._finish_outcome(first)

    def _record_pass(self, outcome: _PollOutcome) -> None:
        self.last_polled_at = _utc_now()
        self._undelivered.extend(outcome.events)

    def _finish_outcome(self, outcome: _PollOutcome) -> float:
        self._flag_pending_activity()
        scope = f" for session {self.claude_session}" if self.claude_session else ""
        delay = self.backoff.next_delay(outcome, scope=scope)
        self._schedule_next(delay)
        return delay

    async def _flush_channel(self) -> None:
        async with self._send_lock:
            while deliverable := self._drain_undelivered():
                await self.channel.send(deliverable)

    def _drain_undelivered(self) -> tuple[ActivityEvent, ...]:
        if not self._undelivered:
            return ()
        queued = tuple(self._undelivered)
        self._undelivered.clear()
        return self.state.unread(queued)

    def _should_coalesce(self, outcome: _PollOutcome) -> bool:
        return (
            bool(outcome.events)
            and self.batch_window > 0
            and not outcome.had_rate_limit
            and outcome.retry_after is None
        )

    async def _poll_followup_pass(self, first: _PollOutcome) -> _PollOutcome | None:
        followup = tuple(
            watch
            for pr in first.active_prs
            if (watch := self.state.watch(pr)) is not None
        )
        if not followup:
            return None
        return await self._poll_once(followup)

    async def _poll_once(
        self, watches: Sequence[WatchState] | None = None
    ) -> _PollOutcome:
        targets = self.state.subscriptions() if watches is None else watches
        if not targets:
            return _PollOutcome()
        if (failure := await self._ensure_reviewers()) is not None:
            return failure
        try:
            results = await self.github.observations(targets)
        except Exception as exc:
            logger.exception("Batch poll failed")
            return _PollOutcome.from_error(exc)
        return self._record_batch_results(targets, results)

    async def _ensure_reviewers(self) -> _PollOutcome | None:
        if self.state.reviewers:
            return None
        try:
            login = await self.github.viewer_login()
        except Exception as exc:
            logger.exception("Could not resolve default reviewer before polling")
            return _PollOutcome.from_error(exc)
        self.state.set_default_reviewers(frozenset({login.lower()}))
        return None

    def _record_batch_results(
        self,
        targets: Sequence[WatchState],
        results: dict[PullRequestRef, PollResult | Exception],
    ) -> _PollOutcome:
        outcome = _PollOutcome()
        logged_errors: set[int] = set()
        active_targets = tuple(
            watch for watch in targets if self.state.watch(watch.pr) is watch
        )
        for watch in active_targets:
            if watch.pr not in results:
                logger.warning("Batch poll omitted result for %s", watch.pr)
                continue
            result = results[watch.pr]
            if isinstance(result, Exception):
                _log_error_once(result, active_targets, results, logged_errors)
                outcome = outcome.merge(_PollOutcome.from_error(result))
                continue
            outcome = outcome.merge(self._record_one(watch, result))
        return outcome

    def _record_one(self, watch: WatchState, result: PollResult) -> _PollOutcome:
        try:
            events = self.state.record_poll(watch, result)
        except Exception:
            logger.exception("Poll failed for %s", watch.pr)
            return _PollOutcome()
        active = (watch.pr,) if events else ()
        return _PollOutcome(events=events, active_prs=active, succeeded=1)

    def _flag_pending_activity(self) -> None:
        """Flag unread wake triggers for the waiter.

        Runs after every poll so a failed write is retried, and runs after the
        batch window so a drain during it leaves nothing to flag.
        """
        if self.claude_session is None:
            return
        triggers = self.state.pending_triggers()
        if not triggers:
            return
        try:
            raise_flag(
                self.claude_session,
                triggers,
                state_dir=self.state_dir,
            )
        except OSError:
            logger.exception(
                "Could not raise the wake flag for %s", self.claude_session
            )


@dataclasses.dataclass(slots=True)
class BackoffPolicy:
    """Compute next poll delay from rate-limit hints and consecutive failures."""

    interval: float
    max_backoff: float = 300.0
    consecutive_failures: int = 0
    last_delay: float | None = None
    last_rate_limited: bool = False
    last_retry_after: float | None = None

    def next_delay(self, outcome: _PollOutcome, *, scope: str = "") -> float:
        retry_after = (
            outcome.retry_after
            if outcome.retry_after is not None and math.isfinite(outcome.retry_after)
            else None
        )
        if retry_after is not None:
            delay = self._retry_after_delay(retry_after, outcome.had_rate_limit, scope)
        elif outcome.needs_exponential_backoff:
            delay = self._transient_delay(outcome, scope)
        else:
            self.consecutive_failures = 0
            delay = self.interval
        self.last_delay = delay
        self.last_rate_limited = outcome.had_rate_limit
        self.last_retry_after = retry_after
        return delay

    def status_dict(self) -> dict[str, Any]:
        return {
            "max_backoff_seconds": self.max_backoff,
            "consecutive_failures": self.consecutive_failures,
            "last_delay_seconds": self.last_delay,
            "last_rate_limited": self.last_rate_limited,
            "last_retry_after_seconds": self.last_retry_after,
        }

    def _retry_after_delay(
        self, retry_after: float, had_rate_limit: bool, scope: str
    ) -> float:
        self.consecutive_failures += 1
        capped = min(max(retry_after, 0.0), _MAX_RATE_LIMIT_SECONDS)
        base = max(self.interval, capped)
        jitter = random.uniform(0.0, min(5.0, base * 0.1))
        delay = min(base + jitter, max(self.interval, _MAX_RATE_LIMIT_SECONDS))
        template = (
            "GitHub rate limit reached%s; backing off for %.1fs (retry-after %.1fs)"
            if had_rate_limit
            else "GitHub requested backoff%s; waiting %.1fs (retry-after %.1fs)"
        )
        logger.warning(template, scope, delay, retry_after)
        return delay

    def _transient_delay(self, outcome: _PollOutcome, scope: str) -> float:
        self.consecutive_failures += 1
        upper = max(self.interval, self.max_backoff)
        exponent = min(self.consecutive_failures, _MAX_BACKOFF_EXPONENT)
        base = min(self.interval * (2**exponent), upper)
        delay = min(max(base * random.uniform(0.75, 1.25), self.interval), upper)
        reason = (
            "GitHub rate limit reached"
            if outcome.had_rate_limit
            else "GitHub poll failed transiently"
        )
        logger.warning(
            "%s%s; backing off for %.1fs (attempt %d)",
            reason,
            scope,
            delay,
            self.consecutive_failures,
        )
        return delay


# --- Outcome aggregation & helpers --------------------------------------------


@dataclasses.dataclass(frozen=True, slots=True)
class _PollOutcome:
    events: tuple[ActivityEvent, ...] = ()
    active_prs: tuple[PullRequestRef, ...] = ()
    succeeded: int = 0
    transient_failures: int = 0
    retry_after: float | None = None
    had_rate_limit: bool = False

    @property
    def needs_exponential_backoff(self) -> bool:
        return self.had_rate_limit or (
            self.succeeded == 0 and self.transient_failures > 0
        )

    @classmethod
    def from_error(cls, exc: Exception) -> _PollOutcome:
        if not isinstance(exc, GitHubError):
            return cls()
        retry = exc.retry_after
        return cls(
            transient_failures=int(exc.transient),
            retry_after=retry if retry is not None and math.isfinite(retry) else None,
            had_rate_limit=exc.rate_limited,
        )

    def merge(self, other: _PollOutcome) -> _PollOutcome:
        active = tuple(dict.fromkeys((*self.active_prs, *other.active_prs)))
        return _PollOutcome(
            events=self.events + other.events,
            active_prs=active,
            succeeded=self.succeeded + other.succeeded,
            transient_failures=self.transient_failures + other.transient_failures,
            retry_after=_max_retry_after(self.retry_after, other.retry_after),
            had_rate_limit=self.had_rate_limit or other.had_rate_limit,
        )

    def with_followup(self, followup: _PollOutcome) -> _PollOutcome:
        merged = self.merge(followup)
        pass2_outage = followup.succeeded == 0 and followup.transient_failures > 0
        return dataclasses.replace(
            merged,
            active_prs=self.active_prs,
            succeeded=0 if pass2_outage else merged.succeeded,
        )


def _log_error_once(
    error: Exception,
    targets: Sequence[WatchState],
    results: dict[PullRequestRef, PollResult | Exception],
    logged_errors: set[int],
) -> None:
    error_id = id(error)
    if error_id in logged_errors:
        return
    logged_errors.add(error_id)
    affected = ", ".join(
        str(watch.pr) for watch in targets if results.get(watch.pr) is error
    )
    logger.error("Poll failed for %s: %s", affected, error, exc_info=error)


def _now() -> float:
    return time.monotonic()


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _max_retry_after(first: float | None, second: float | None) -> float | None:
    if second is None or not math.isfinite(second):
        return first
    if first is None or not math.isfinite(first):
        return second
    return max(first, second)


_MAX_RATE_LIMIT_SECONDS = 3_600.0
_MAX_BACKOFF_EXPONENT = 30
