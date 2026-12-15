"""Claude Code channel messages and transport."""

from __future__ import annotations

import dataclasses
import logging
from typing import Any, Self

from mcp.server.session import ServerSession
from mcp.types import Notification

from .models import ActivityEvent, PullRequestRef

__all__ = ["ChannelMessage", "ClaudeChannel"]

logger = logging.getLogger("ghark")


@dataclasses.dataclass(slots=True)
class ClaudeChannel:
    """Write best-effort channel notifications to the active MCP session.

    ``send`` never raises: it runs in the poller task, and an exception there
    ends the server process along with every subscription.
    """

    _session: ServerSession | None = dataclasses.field(default=None, repr=False)

    def attach(self, session: ServerSession) -> None:
        self._session = session

    async def send(self, events: tuple[ActivityEvent, ...]) -> None:
        if self._session is None:
            return
        for message in ChannelMessage.from_events(events):
            try:
                # The session adds the JSON-RPC envelope; pass only the body.
                notification = Notification[dict[str, Any], str](
                    method="notifications/claude/channel",
                    params=message.as_dict(),
                )
                await self._session.send_notification(notification)  # type: ignore[arg-type]
            except Exception:
                logger.exception(
                    "Channel delivery failed for %s#%s", message.repo, message.number
                )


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
