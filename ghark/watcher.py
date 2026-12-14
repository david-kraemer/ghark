"""Poll subscriptions and pass new activity to the session state and channel."""

import asyncio
import dataclasses
import logging

from .channel import ClaudeChannel
from .github import GitHubClient
from .models import ActivityEvent, ActivityKind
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
            await asyncio.sleep(self.interval)
            await self.poll()

    async def poll(self) -> None:
        """Poll every watch once, coalesce bursts over ``batch_window``, then deliver.

        Nothing here may raise: an exception ends the server process.
        """
        batch = await self._poll_once()
        if batch and self.batch_window > 0:
            await asyncio.sleep(self.batch_window)
            batch.extend(await self._poll_once())
        self._flag_pending_activity()
        deliverable = self.state.unread(batch)
        if deliverable:
            await self.channel.send(deliverable)

    async def _poll_once(self) -> list[ActivityEvent]:
        batch: list[ActivityEvent] = []
        for watch in self.state.subscriptions():
            try:
                result = await self.github.observation(watch)
                batch.extend(self.state.record_poll(watch, result))
            except Exception:
                logger.exception("Poll failed for %s", watch.pr)
        return batch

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
