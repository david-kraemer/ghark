"""Poll subscriptions and pass new activity to the session state and channel."""

import dataclasses
import logging
import random
from collections.abc import Sequence

import anyio

from .channel import ClaudeChannel
from .github import GitHubClient, GitHubError
from .models import ActivityEvent, ActivityKind, PullRequestRef, WatchState
from .session import SessionState
from .wake import raise_flag

__all__ = ["PullRequestPoller"]

logger = logging.getLogger("ghark")

_MAX_RATE_LIMIT_SECONDS = 3_600.0
_MAX_BACKOFF_EXPONENT = 30


@dataclasses.dataclass(frozen=True, slots=True)
class _PollOutcome:
    events: tuple[ActivityEvent, ...]
    active_prs: tuple[PullRequestRef, ...]
    succeeded: int = 0
    transient_failures: int = 0
    retry_after: float | None = None
    had_rate_limit: bool = False


def _is_rate_limit_error(exc: Exception) -> bool:
    if not isinstance(exc, GitHubError):
        return False
    if exc.retry_after is not None:
        return True
    if exc.transient:
        detail = str(exc).lower()
        if "rate limit" in detail or "429" in detail:
            return True
    return False


def _max_retry_after(first: float | None, second: float | None) -> float | None:
    if first is None:
        return second
    if second is None:
        return first
    return max(first, second)


def _combine_outcomes(first: _PollOutcome, second: _PollOutcome) -> _PollOutcome:
    return _PollOutcome(
        events=first.events + second.events,
        active_prs=first.active_prs,
        succeeded=first.succeeded + second.succeeded,
        transient_failures=first.transient_failures + second.transient_failures,
        retry_after=_max_retry_after(first.retry_after, second.retry_after),
        had_rate_limit=first.had_rate_limit or second.had_rate_limit,
    )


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
    _consecutive_failures: int = dataclasses.field(default=0, init=False, repr=False)

    async def run(self) -> None:
        delay = self.interval
        while True:
            await anyio.sleep(delay)
            delay = await self.poll()

    async def poll(self) -> float:
        """Poll every watch once, coalesce bursts over ``batch_window``, then deliver.

        Nothing here may raise: an exception ends the server process.
        """
        outcome = await self._poll_once()
        batch = list(outcome.events)
        if batch and self.batch_window > 0 and not outcome.had_rate_limit:
            await anyio.sleep(self.batch_window)
            followup = tuple(
                watch
                for pr in outcome.active_prs
                if (watch := self.state.watch(pr)) is not None
            )
            if followup:
                more = await self._poll_once(followup)
                batch.extend(more.events)
                outcome = _combine_outcomes(outcome, more)
        self._flag_pending_activity()
        deliverable = self.state.unread(batch)
        if deliverable:
            await self.channel.send(deliverable)
        return self._next_delay(outcome)

    async def _poll_once(
        self, watches: Sequence[WatchState] | None = None
    ) -> _PollOutcome:
        targets = self.state.subscriptions() if watches is None else watches
        if not targets:
            return _PollOutcome((), ())

        batch: list[ActivityEvent] = []
        active_prs: list[PullRequestRef] = []
        seen_active: set[PullRequestRef] = set()
        succeeded = 0
        transient_failures = 0
        retry_after: float | None = None
        had_rate_limit = False

        def record_failure(exc: Exception) -> None:
            nonlocal transient_failures, retry_after, had_rate_limit
            if isinstance(exc, GitHubError):
                retry_after = _max_retry_after(retry_after, exc.retry_after)
                if _is_rate_limit_error(exc):
                    had_rate_limit = True
                if exc.transient:
                    transient_failures += 1

        if hasattr(self.github, "observations"):
            try:
                results = await self.github.observations(targets)
            except Exception as exc:
                logger.exception("Batch poll failed")
                record_failure(exc)
                return _PollOutcome(
                    (),
                    (),
                    succeeded=0,
                    transient_failures=transient_failures,
                    retry_after=retry_after,
                    had_rate_limit=had_rate_limit,
                )
            for watch in targets:
                if watch.pr not in results:
                    logger.warning("Batch poll omitted result for %s", watch.pr)
                    continue
                result = results[watch.pr]
                if isinstance(result, Exception):
                    logger.error(
                        "Poll failed for %s: %s",
                        watch.pr,
                        result,
                        exc_info=result,
                    )
                    record_failure(result)
                    continue
                try:
                    events = self.state.record_poll(watch, result)
                except Exception:
                    logger.exception("Poll failed for %s", watch.pr)
                    continue
                succeeded += 1
                if events:
                    batch.extend(events)
                    if watch.pr not in seen_active:
                        seen_active.add(watch.pr)
                        active_prs.append(watch.pr)
        else:
            for watch in targets:
                try:
                    result = await self.github.observation(watch)
                except Exception as exc:
                    logger.exception("Poll failed for %s", watch.pr)
                    record_failure(exc)
                    continue
                try:
                    events = self.state.record_poll(watch, result)
                except Exception:
                    logger.exception("Poll failed for %s", watch.pr)
                    continue
                succeeded += 1
                if events:
                    batch.extend(events)
                    if watch.pr not in seen_active:
                        seen_active.add(watch.pr)
                        active_prs.append(watch.pr)

        return _PollOutcome(
            events=tuple(batch),
            active_prs=tuple(active_prs),
            succeeded=succeeded,
            transient_failures=transient_failures,
            retry_after=retry_after,
            had_rate_limit=had_rate_limit,
        )

    def _next_delay(self, outcome: _PollOutcome) -> float:
        scope = f" for session {self.claude_session}" if self.claude_session else ""
        if outcome.retry_after is not None:
            self._consecutive_failures += 1
            capped = min(max(outcome.retry_after, 0.0), _MAX_RATE_LIMIT_SECONDS)
            base = max(self.interval, capped)
            jitter = random.uniform(0.0, min(5.0, base * 0.1))
            upper = max(self.interval, _MAX_RATE_LIMIT_SECONDS)
            delay = min(base + jitter, upper)
            logger.warning(
                "GitHub rate limit reached%s; backing off for %.1fs "
                "(retry-after %.1fs)",
                scope,
                delay,
                outcome.retry_after,
            )
            return delay

        if outcome.had_rate_limit or (
            outcome.succeeded == 0 and outcome.transient_failures > 0
        ):
            self._consecutive_failures += 1
            delay = self._exponential_backoff()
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
                self._consecutive_failures,
            )
            return delay

        self._consecutive_failures = 0
        return self.interval

    def _exponential_backoff(self) -> float:
        upper = max(self.interval, self.max_backoff)
        exponent = min(self._consecutive_failures, _MAX_BACKOFF_EXPONENT)
        base = min(self.interval * (2**exponent), upper)
        jittered = base * random.uniform(0.75, 1.25)
        return min(max(jittered, self.interval), upper)

    def _flag_pending_activity(self) -> None:
        """Flag unread review requests, merges, and closes for the waiter.

        Runs after every poll, not only one that found events, so a failed
        write is retried. It follows the batch window: a drain during it leaves
        nothing to flag.
        """
        if self.claude_session is None:
            return
        requests = self.state.review_requests()
        merged = self.state.pending_prs(ActivityKind.MERGED)
        closed = self.state.pending_prs(ActivityKind.CLOSED)
        if not (requests or merged or closed):
            return
        try:
            raise_flag(self.claude_session, requests, merged=merged, closed=closed)
        except OSError:
            logger.exception(
                "Could not raise the wake flag for %s", self.claude_session
            )
