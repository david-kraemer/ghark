"""Poll subscriptions and pass new activity to the session state and channel."""

from __future__ import annotations

import dataclasses
import logging
import math
import pathlib
import random
from collections.abc import Sequence

import anyio

from .channel import ClaudeChannel
from .gh import GitHubClient, GitHubError
from .models import (
    ActivityEvent,
    ActivityKind,
    PollResult,
    PullRequestRef,
    WatchState,
)
from .session import SessionState
from .wake import raise_flag

__all__ = ["BackoffPolicy", "PullRequestPoller"]

logger = logging.getLogger("ghark")


@dataclasses.dataclass(slots=True)
class PullRequestPoller:
    """Coordinate API reads without owning subscription or queue state."""

    github: GitHubClient
    state: SessionState
    channel: ClaudeChannel
    #: Claude Code session whose waiter to wake; ``None`` outside Claude Code.
    claude_session: str | None
    interval: float
    batch_window: float
    max_backoff: float = 300.0
    state_dir: pathlib.Path | None = None
    backoff: BackoffPolicy = dataclasses.field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.backoff = BackoffPolicy(self.interval, self.max_backoff)

    async def run(self) -> None:
        delay = 0.0 if self.state.subscriptions() else self.interval
        while True:
            await anyio.sleep(delay)
            delay = await self.poll()

    async def poll(self) -> float:
        """Poll every watch once, coalesce bursts over ``batch_window``, then deliver.

        Nothing here may raise: an exception ends the server process.
        """
        outcome = await self._poll_once()
        if self._should_coalesce(outcome):
            await anyio.sleep(self.batch_window)
            outcome = await self._poll_followup(outcome)
        self._flag_pending_activity()
        deliverable = self.state.unread(outcome.events)
        if deliverable:
            await self.channel.send(deliverable)
        scope = f" for session {self.claude_session}" if self.claude_session else ""
        return self.backoff.next_delay(outcome, scope=scope)

    def _should_coalesce(self, outcome: _PollOutcome) -> bool:
        return (
            bool(outcome.events)
            and self.batch_window > 0
            and not outcome.had_rate_limit
            and outcome.retry_after is None
        )

    async def _poll_followup(self, first: _PollOutcome) -> _PollOutcome:
        followup = tuple(
            watch
            for pr in first.active_prs
            if (watch := self.state.watch(pr)) is not None
        )
        if not followup:
            return first
        more = await self._poll_once(followup)
        return first.with_followup(more)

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
        viewer_login = getattr(self.github, "viewer_login", None)
        if self.state.reviewers or viewer_login is None:
            return None
        try:
            login = await viewer_login()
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
        for watch in targets:
            if watch.pr not in results:
                logger.warning("Batch poll omitted result for %s", watch.pr)
                continue
            result = results[watch.pr]
            if isinstance(result, Exception):
                _log_error_once(result, targets, results, logged_errors)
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
        """Flag unread review requests, merges, and closes for the waiter.

        Runs after every poll so a failed write is retried, and runs after the
        batch window so a drain during it leaves nothing to flag.
        """
        if self.claude_session is None:
            return
        requests = self.state.review_requests()
        merged = self.state.pending_prs(ActivityKind.MERGED)
        closed = self.state.pending_prs(ActivityKind.CLOSED)
        if not (requests or merged or closed):
            return
        try:
            raise_flag(
                self.claude_session,
                requests,
                merged=merged,
                closed=closed,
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

    def next_delay(self, outcome: _PollOutcome, *, scope: str = "") -> float:
        if outcome.retry_after is not None and math.isfinite(outcome.retry_after):
            return self._retry_after_delay(outcome, scope)
        if outcome.needs_exponential_backoff:
            return self._transient_delay(outcome, scope)
        self.consecutive_failures = 0
        return self.interval

    def _retry_after_delay(self, outcome: _PollOutcome, scope: str) -> float:
        assert outcome.retry_after is not None
        self.consecutive_failures += 1
        capped = min(max(outcome.retry_after, 0.0), _MAX_RATE_LIMIT_SECONDS)
        base = max(self.interval, capped)
        jitter = random.uniform(0.0, min(5.0, base * 0.1))
        delay = min(base + jitter, max(self.interval, _MAX_RATE_LIMIT_SECONDS))
        template = (
            "GitHub rate limit reached%s; backing off for %.1fs (retry-after %.1fs)"
            if outcome.had_rate_limit
            else "GitHub requested backoff%s; waiting %.1fs (retry-after %.1fs)"
        )
        logger.warning(template, scope, delay, outcome.retry_after)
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
        return cls(
            transient_failures=int(exc.transient),
            retry_after=_max_retry_after(None, exc.retry_after),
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
        pass2_outage = followup.succeeded == 0 and followup.transient_failures > 0
        return _PollOutcome(
            events=self.events + followup.events,
            active_prs=self.active_prs,
            succeeded=0 if pass2_outage else self.succeeded + followup.succeeded,
            transient_failures=self.transient_failures + followup.transient_failures,
            retry_after=_max_retry_after(self.retry_after, followup.retry_after),
            had_rate_limit=self.had_rate_limit or followup.had_rate_limit,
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


def _max_retry_after(first: float | None, second: float | None) -> float | None:
    if second is None or not math.isfinite(second):
        return first
    if first is None or not math.isfinite(first):
        return second
    return max(first, second)


_MAX_RATE_LIMIT_SECONDS = 3_600.0
_MAX_BACKOFF_EXPONENT = 30
