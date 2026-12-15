"""Immutable process settings."""

import dataclasses
import importlib.metadata
import logging
import math
import os
import pathlib

from .git import github_token
from .models import (
    DEFAULT_GITHUB_HOST,
    DEFAULT_WAKE_TRIGGERS,
    WakeTrigger,
    normalize_reviewers,
    parse_wake_triggers,
    validate_github_host,
)
from .wake import ghark_state_dir

__all__ = [
    "Settings",
    "ghark_batch_seconds",
    "ghark_discover",
    "ghark_host",
    "ghark_log_file",
    "ghark_poll_seconds",
    "ghark_project_dir",
    "ghark_reviewers",
    "ghark_wake_on",
    "ghark_working_dir",
    "package_version",
    "settings_from_env",
]

logger = logging.getLogger("ghark")


@dataclasses.dataclass(frozen=True, slots=True)
class Settings:
    github_token: str = dataclasses.field(repr=False)
    host: str = DEFAULT_GITHUB_HOST
    poll_interval: float = 30
    batch_window: float = 5
    max_pending_events: int = 1_000
    reviewers: frozenset[str] = frozenset()
    wake_on: frozenset[WakeTrigger] = DEFAULT_WAKE_TRIGGERS
    discover: bool = True
    project_dir: pathlib.Path = pathlib.Path()
    working_dir: pathlib.Path | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "host", validate_github_host(self.host))


def settings_from_env() -> Settings:
    host = ghark_host()
    return Settings(
        github_token=github_token(host=host),
        host=host,
        poll_interval=ghark_poll_seconds(),
        batch_window=ghark_batch_seconds(),
        reviewers=ghark_reviewers(),
        wake_on=ghark_wake_on(),
        discover=ghark_discover(),
        project_dir=ghark_project_dir(),
        working_dir=ghark_working_dir(),
    )


def ghark_host() -> str:
    """GitHub host from ``GHARK_HOST``, else ``GH_HOST``, else ``github.com``."""
    raw = (
        os.environ.get("GHARK_HOST", "").strip()
        or os.environ.get("GH_HOST", "").strip()
    )
    return validate_github_host(raw) if raw else DEFAULT_GITHUB_HOST


def ghark_poll_seconds(default: float = 30, minimum: float = 5) -> float:
    return _env_seconds("GHARK_POLL_SECONDS", default, minimum)


def ghark_batch_seconds(default: float = 5, minimum: float = 0) -> float:
    return _env_seconds("GHARK_BATCH_SECONDS", default, minimum)


def ghark_reviewers() -> frozenset[str]:
    """Logins in ``GHARK_REVIEWERS``; empty means the token's owner."""
    return normalize_reviewers(os.environ.get("GHARK_REVIEWERS", "").split(","))


def ghark_wake_on() -> frozenset[WakeTrigger]:
    """Wake triggers in ``GHARK_WAKE_ON``; empty uses ``DEFAULT_WAKE_TRIGGERS``."""
    raw = os.environ.get("GHARK_WAKE_ON", "")
    try:
        return parse_wake_triggers(raw, base=DEFAULT_WAKE_TRIGGERS)
    except ValueError as exc:
        logger.warning(
            "Ignoring invalid GHARK_WAKE_ON=%r (%s); using defaults.", raw, exc
        )
        return DEFAULT_WAKE_TRIGGERS


def ghark_discover() -> bool:
    """Whether to subscribe at startup to the PRs this session owns.

    ``GHARK_DISCOVER`` set to ``0``, ``false``, ``no`` or ``off`` disables it.
    """
    value = os.environ.get("GHARK_DISCOVER", "1").strip().lower()
    return value not in {"0", "false", "no", "off"}


def ghark_project_dir() -> pathlib.Path:
    """The client's project directory, where discovery looks for a checkout.

    The working directory is a poor default: ``uv run --directory`` moves it to
    the ghark checkout. Claude Code sets ``CLAUDE_PROJECT_DIR`` for stdio
    servers; ``PWD`` is inherited from the client and survives uv's chdir.
    """
    path = os.environ.get("CLAUDE_PROJECT_DIR") or os.environ.get("PWD")
    return pathlib.Path(path) if path else pathlib.Path.cwd()


def ghark_working_dir() -> pathlib.Path | None:
    """The inherited ``PWD`` directory, if set, for worktree discovery."""
    path = os.environ.get("PWD")
    return pathlib.Path(path) if path else None


def ghark_log_file() -> pathlib.Path:
    """Log path; the MCP client may not keep the server's stderr."""
    if path := os.environ.get("GHARK_LOG_FILE"):
        return pathlib.Path(path).expanduser()
    return ghark_state_dir() / "ghark.log"


def package_version() -> str:
    """Installed ``ghark`` distribution version, or ``0.0.0`` when unavailable."""
    try:
        return importlib.metadata.version("ghark")
    except importlib.metadata.PackageNotFoundError:
        return "0.0.0"


def _env_seconds(key: str, default: float, minimum: float) -> float:
    try:
        value = float(os.environ.get(key, default))
    except ValueError:
        value = default
    return max(minimum, value) if math.isfinite(value) else default
