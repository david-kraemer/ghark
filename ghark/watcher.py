"""Poll subscriptions and pass new activity to the session state and channel."""

import dataclasses
import logging
import math
import pathlib
import random
from collections.abc import Sequence

import anyio

from .channel import ClaudeChannel
from .gh.client import GitHubClient, GitHubError
from .models import (
    ActivityEvent,
    ActivityKind,
    PollResult,
    PullRequestRef,
    WatchState,
)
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


def _max_retry_after(first: float | None, second: float | None) -> float | None:
    if second is None or not math.isfinite(second):
        return first
    if first is None or not math.isfinite(first):
        return second
    return max(first, second)


def _failure_outcome(exc: Exception) -> _PollOutcome:
    if not isinstance(exc, GitHubError):
        return _PollOutcome((), ())
    return _PollOutcome(
        (),
        (),
        succeeded=0,
        transient_failures=int(exc.transient),
        retry_after=_max_retry_after(None, exc.retry_after),
        had_rate_limit=exc.rate_limited,
    )


def _group_shared_errors(
    targets: Sequence[WatchState],
    results: dict[PullRequestRef, PollResult | Exception],
) -> dict[int, list[PullRequestRef]]:
    shared_error_prs: dict[int, list[PullRequestRef]] = {}
    for watch in targets:
        result = results.get(watch.pr)
        if isinstance(result, Exception):
            shared_error_prs.setdefault(id(result), []).append(watch.pr)
    return shared_error_prs


def _log_shared_poll_error(
    error: Exception,
    shared_error_prs: dict[int, list[PullRequestRef]],
    seen_errors: set[int],
) -> None:
    error_id = id(error)
    if error_id in seen_errors:
        return
    seen_errors.add(error_id)
    affected = ", ".join(str(pr) for pr in shared_error_prs[error_id])
    logger.error("Poll failed for %s: %s", affected, error, exc_info=error)


def _combine_outcomes(first: _PollOutcome, second: _PollOutcome) -> _PollOutcome:
    pass2_outage = second.succeeded == 0 and second.transient_failures > 0
    return _PollOutcome(
        events=first.events + second.events,
        active_prs=first.active_prs,
        succeeded=0 if pass2_outage else first.succeeded + second.succeeded,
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
    state_dir: pathlib.Path | None = None
    _consecutive_failures: int = dataclasses.field(default=0, init=False, repr=False)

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
        batch = list(outcome.events)
        if (
            batch
            and self.batch_window > 0
            and not outcome.had_rate_limit
            and outcome.retry_after is None
        ):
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
        if (failure := await self._ensure_reviewers()) is not None:
            return failure
        try:
            results = await self.github.observations(targets)
        except Exception as exc:
            logger.exception("Batch poll failed")
            return _failure_outcome(exc)
        return self._record_batch_results(targets, results)

    async def _ensure_reviewers(self) -> _PollOutcome | None:
        if self.state.reviewers or not hasattr(self.github, "viewer_login"):
            return None
        try:
            login = await self.github.viewer_login()
        except Exception as exc:
            logger.exception("Could not resolve default reviewer before polling")
            return _failure_outcome(exc)
        self.state.set_default_reviewers(frozenset({login.lower()}))
        return None

    def _record_batch_results(
        self,
        targets: Sequence[WatchState],
        results: dict[PullRequestRef, PollResult | Exception],
    ) -> _PollOutcome:
        shared_error_prs = _group_shared_errors(targets, results)
        batch: list[ActivityEvent] = []
        active_prs: list[PullRequestRef] = []
        seen_active: set[PullRequestRef] = set()
        seen_errors: set[int] = set()
        succeeded = 0
        transient_failures = 0
        retry_after: float | None = None
        had_rate_limit = False

        for watch in targets:
            if watch.pr not in results:
                logger.warning("Batch poll omitted result for %s", watch.pr)
                continue
            result = results[watch.pr]
            if isinstance(result, Exception):
                _log_shared_poll_error(result, shared_error_prs, seen_errors)
                if isinstance(result, GitHubError):
                    retry_after = _max_retry_after(retry_after, result.retry_after)
                    had_rate_limit = had_rate_limit or result.rate_limited
                    transient_failures += int(result.transient)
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
        if outcome.retry_after is not None and math.isfinite(outcome.retry_after):
            self._consecutive_failures += 1
            capped = min(max(outcome.retry_after, 0.0), _MAX_RATE_LIMIT_SECONDS)
            base = max(self.interval, capped)
            jitter = random.uniform(0.0, min(5.0, base * 0.1))
            upper = max(self.interval, _MAX_RATE_LIMIT_SECONDS)
            delay = min(base + jitter, upper)
            if outcome.had_rate_limit:
                logger.warning(
                    "GitHub rate limit reached%s; backing off for %.1fs "
                    "(retry-after %.1fs)",
                    scope,
                    delay,
                    outcome.retry_after,
                )
            else:
                logger.warning(
                    "GitHub requested backoff%s; waiting %.1fs (retry-after %.1fs)",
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
