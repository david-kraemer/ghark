"""Poll subscriptions and pass new activity to the session state and channel."""

import dataclasses
import logging
from collections.abc import Sequence

import anyio

from .channel import ClaudeChannel
from .github import GitHubClient
from .models import ActivityEvent, ActivityKind, PullRequestRef, WatchState
from .session import SessionState
from .wake import raise_flag

__all__ = ["PullRequestPoller"]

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

    async def run(self) -> None:
        while True:
            await anyio.sleep(self.interval)
            await self.poll()

    async def poll(self) -> None:
        """Poll every watch once, coalesce bursts over ``batch_window``, then deliver.

        Nothing here may raise: an exception ends the server process.
        """
        batch, active_prs = await self._poll_once()
        if batch and self.batch_window > 0:
            await anyio.sleep(self.batch_window)
            followup = tuple(
                watch
                for pr in active_prs
                if (watch := self.state.watch(pr)) is not None
            )
            if followup:
                more, _ = await self._poll_once(followup)
                batch.extend(more)
        self._flag_pending_activity()
        deliverable = self.state.unread(batch)
        if deliverable:
            await self.channel.send(deliverable)

    async def _poll_once(
        self, watches: Sequence[WatchState] | None = None
    ) -> tuple[list[ActivityEvent], list[PullRequestRef]]:
        targets = self.state.subscriptions() if watches is None else watches
        if not targets:
            return [], []

        batch: list[ActivityEvent] = []
        active_prs: list[PullRequestRef] = []
        seen_active: set[PullRequestRef] = set()

        if hasattr(self.github, "observations"):
            try:
                results = await self.github.observations(targets)
            except Exception:
                logger.exception("Batch poll failed")
                return [], []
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
                    continue
                try:
                    events = self.state.record_poll(watch, result)
                except Exception:
                    logger.exception("Poll failed for %s", watch.pr)
                    continue
                if events:
                    batch.extend(events)
                    if watch.pr not in seen_active:
                        seen_active.add(watch.pr)
                        active_prs.append(watch.pr)
        else:
            for watch in targets:
                try:
                    result = await self.github.observation(watch)
                    events = self.state.record_poll(watch, result)
                except Exception:
                    logger.exception("Poll failed for %s", watch.pr)
                    continue
                if events:
                    batch.extend(events)
                    if watch.pr not in seen_active:
                        seen_active.add(watch.pr)
                        active_prs.append(watch.pr)

        return batch, active_prs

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
