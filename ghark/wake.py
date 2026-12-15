"""Wake an idle Claude Code session on review requests, merges, or closes.

Three files per Claude Code session, in the state directory, carry the
protocol between the server and the waiter:

- ``<session>.alive`` is locked by the session's server for its whole life.
  The kernel releases the lock however the server dies. It stores versioned
  JSON with the server's process ID and its parent and grandparent process IDs,
  one of which is Claude Code's.
- ``<session>.pending`` stores versioned JSON naming the server's ``lease_pid``
  and PRs with unread review requests, merges, or closes grouped by trigger.
  The server raises it after a poll and lowers it on drain.
- ``<session>.waiter`` is locked by the one waiter allowed per session.

The waiter runs as a Claude Code ``asyncRewake`` hook, armed at session start
and again after every ``pending_events`` call. It exits with status 2 when the
flag is raised under a live server whose ``pid`` matches the flag's
``lease_pid``, which wakes Claude even when the session is idle. Hooks are
short-lived processes, so this module imports only the standard library and
``ghark.models``.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import json
import logging
import math
import os
import pathlib
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import Any, TextIO

from .models import (
    PullRequestRef,
    WakeTrigger,
    is_valid_session_id,
    validate_session_id,
)

__all__ = [
    "DEFAULT_TIMEOUT",
    "FLAG_VERSION",
    "LEASE_VERSION",
    "LiveLease",
    "WakeFlag",
    "active_leases",
    "claude_pid",
    "claude_session_id",
    "clear_flag",
    "ghark_state_dir",
    "hook_session_id",
    "hook_timeout",
    "pending_flag",
    "raise_flag",
    "server_ancestors",
    "server_lease",
    "sweep_state",
    "wait",
    "wake_after",
    "wake_hook",
    "wake_message",
    "write_text_atomic",
]

logger = logging.getLogger("ghark")

FLAG_VERSION = 1
LEASE_VERSION = 1


@dataclasses.dataclass(frozen=True, slots=True)
class LiveLease:
    """Metadata read from a currently locked ``<session>.alive`` lease file."""

    session: str
    pid: int | None
    ancestors: tuple[int, ...]


@dataclasses.dataclass(frozen=True, slots=True)
class WakeFlag:
    """Decoded contents of a session's ``.pending`` wake flag."""

    lease_pid: int | None = None
    triggers: tuple[tuple[str, tuple[str, ...]], ...] = ()

    def prs(self, trigger: str) -> tuple[str, ...]:
        """PR references flagged under ``trigger``, or an empty tuple."""
        for name, refs in self.triggers:
            if name == trigger:
                return refs
        return ()


# --- The waiter ---------------------------------------------------------------


def wake_hook() -> None:
    """Run the waiter as an ``asyncRewake`` hook and exit with its status."""
    try:
        event = json.load(sys.stdin)
    except (json.JSONDecodeError, UnicodeDecodeError):
        event = None
    session = hook_session_id(event, os.environ)
    if session is None:
        sys.exit(QUIET)
    deadline = time.monotonic() + wake_after(hook_timeout(sys.argv))
    message = wait(session, deadline, claude_pid(os.environ))
    if message is None:
        sys.exit(QUIET)
    print(message, file=sys.stderr)
    sys.exit(WAKE)


def wait(
    session: str,
    deadline: float,
    claude: int | None = None,
    *,
    state_dir: pathlib.Path | None = None,
) -> str | None:
    """Block until this session should wake; return what to tell Claude.

    Return ``None`` at once when another waiter holds this session, and
    ``None`` once no server has held the lease for ``SERVER_GRACE`` seconds.
    """
    directory = _resolve_state_dir(state_dir)
    with _exclusive(_waiter_file(session, state_dir=directory)) as held:
        if not held:
            return None
        last_served = time.monotonic()
        cached: str | None = None
        while True:
            now = time.monotonic()
            served = _served_session(
                session, claude, cached=cached, state_dir=directory
            )
            cached = served.session if served is not None else None
            flag: WakeFlag | None = None
            if served is not None:
                last_served = now
                flag = _read_flag(
                    served.session, expected_pid=served.pid, state_dir=directory
                )
            if now - last_served >= SERVER_GRACE:
                return None
            if (message := wake_message(flag, overdue=now >= deadline)) is not None:
                return message
            time.sleep(POLL_SECONDS)


def wake_message(flag: WakeFlag | None, overdue: bool) -> str | None:
    """What to tell Claude, or ``None`` to keep waiting."""
    if flag is not None and (message := _format_wake_flag(flag)) is not None:
        return message
    if overdue:
        return (
            "ghark: the review watch is about to time out. Call pending_events "
            "to re-arm it, and address any review requests."
        )
    return None


def wake_after(timeout: float) -> float:
    """Seconds the waiter may wait under a hook ``timeout``."""
    return timeout - min(MAX_MARGIN, timeout / 10)


def hook_session_id(event: Any, environ: Mapping[str, str]) -> str | None:
    """The session ID from the hook input, else from the environment."""
    session = event.get("session_id") if isinstance(event, dict) else None
    if isinstance(session, str) and is_valid_session_id(session):
        return session
    return claude_session_id(environ)


def hook_timeout(argv: Sequence[str]) -> float:
    """The hook ``timeout`` named by the first argument, else the default."""
    try:
        timeout = float(argv[1])
    except (IndexError, ValueError):
        return DEFAULT_TIMEOUT
    return timeout if math.isfinite(timeout) and timeout > 0 else DEFAULT_TIMEOUT


# --- The server's side --------------------------------------------------------


@contextlib.contextmanager
def server_lease(
    session: str,
    ancestors: Sequence[int] = (),
    *,
    pid: int | None = None,
    state_dir: pathlib.Path | None = None,
) -> Iterator[bool]:
    """Hold this session's lease while serving, after lowering a stale flag."""
    validate_session_id(session)
    lease_pid = _resolve_pid(pid, "server")
    directory = _resolve_state_dir(state_dir)
    with _exclusive(_lease_file(session, state_dir=directory), wait=LEASE_WAIT) as lock:
        if lock is not None:
            clear_flag(session, state_dir=directory)
            _write_lease(lock, lease_pid, ancestors)
        else:
            logger.warning("Another ghark server holds session %s.", session)
        try:
            yield lock is not None
        finally:
            if lock is not None:
                _clear_flag_quietly(session, directory)


def server_ancestors() -> tuple[int, ...]:
    """This process's parent and grandparent IDs, nearest first."""
    ancestors: list[int] = []
    pid = os.getppid()
    while pid > 1 and len(ancestors) < ANCESTOR_DEPTH:
        ancestors.append(pid)
        pid = _parent_pid(pid)
    return tuple(ancestors)


def raise_flag(
    session: str,
    triggers: Mapping[str, Iterable[PullRequestRef]],
    *,
    lease_pid: int | None = None,
    state_dir: pathlib.Path | None = None,
) -> None:
    """Flag unread PR wake triggers for this session's waiter."""
    validate_session_id(session)
    resolved_pid = _resolve_pid(lease_pid, "lease")

    serialized = {
        str(name): pr_list
        for name, refs in triggers.items()
        if (pr_list := list(dict.fromkeys(str(pr) for pr in refs)))
    }
    if not serialized:
        raise ValueError("At least one PR trigger is required to raise a wake flag.")

    payload = {
        "version": FLAG_VERSION,
        "lease_pid": resolved_pid,
        "triggers": serialized,
    }
    write_text_atomic(
        pending_flag(session, state_dir=state_dir), json.dumps(payload) + "\n"
    )


def clear_flag(session: str, *, state_dir: pathlib.Path | None = None) -> None:
    """Lower this session's flag; ``pending_events`` has drained the queue."""
    pending_flag(session, state_dir=state_dir).unlink(missing_ok=True)


def active_leases(*, state_dir: pathlib.Path | None = None) -> tuple[LiveLease, ...]:
    """Return currently held live server leases in ``state_dir``."""
    directory = _resolve_state_dir(state_dir)
    try:
        paths = sorted(directory.glob("*.alive"))
    except OSError:
        return ()
    leases: list[LiveLease] = []
    for lease_path in paths:
        if not is_valid_session_id(lease_path.stem):
            continue
        if (lease := _live_lease(lease_path.stem, state_dir=directory)) is not None:
            leases.append(lease)
    return tuple(leases)


def sweep_state(now: float, *, state_dir: pathlib.Path | None = None) -> None:
    """Delete state files abandoned by sessions that ended long ago."""
    directory = _resolve_state_dir(state_dir)
    try:
        entries = list(directory.iterdir())
    except OSError:
        return
    for path in entries:
        with contextlib.suppress(OSError):
            _sweep_entry(path, now, directory)


# --- Files and environment ----------------------------------------------------


def pending_flag(
    session: str, *, state_dir: pathlib.Path | None = None
) -> pathlib.Path:
    """Flag for this session's unread review requests, merges, or closes."""
    return _session_file(session, ".pending", state_dir)


def claude_session_id(environ: Mapping[str, str] = os.environ) -> str | None:
    """The Claude Code session ID that Claude Code sets in its children's env."""
    session = environ.get("CLAUDE_CODE_SESSION_ID", "")
    return session if is_valid_session_id(session) else None


def claude_pid(environ: Mapping[str, str] = os.environ) -> int | None:
    """Claude Code's process ID, which Claude Code sets in its hooks' env."""
    return _parse_ascii_pid(environ.get("CLAUDE_PID", ""))


def ghark_state_dir() -> pathlib.Path:
    """Directory for the log and the per-session wake files."""
    state = os.environ.get("XDG_STATE_HOME") or pathlib.Path.home() / ".local/state"
    return pathlib.Path(state) / "ghark"


def write_text_atomic(path: pathlib.Path, content: str) -> None:
    """Atomically write ``content`` to ``path`` via a sibling staging file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    staging_path: pathlib.Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as staging:
            staging_path = pathlib.Path(staging.name)
            staging.write(content)
        os.replace(staging_path, path)
    finally:
        if staging_path is not None:
            with contextlib.suppress(OSError):
                staging_path.unlink(missing_ok=True)


# --- Internal lease, lock, and state helpers ----------------------------------


def _format_wake_flag(flag: WakeFlag) -> str | None:
    by_name = dict(flag.triggers)
    requests = by_name.get(WakeTrigger.REVIEW, ())
    parts = _describe_non_review_triggers(flag, by_name)
    if not parts:
        if not requests:
            return None
        return (
            f"ghark: the reviewer left review requests on {', '.join(requests)}. "
            "Call pending_events and address them."
        )
    action = _wake_action_prompt(by_name)
    message = f"ghark: {' '.join(parts)} {action}"
    if requests:
        message += f" Address the review requests on {', '.join(requests)}."
    return message


def _describe_non_review_triggers(
    flag: WakeFlag, by_name: Mapping[str, tuple[str, ...]]
) -> list[str]:
    parts: list[str] = []
    for trigger, template in _TRIGGER_SPECS:
        if refs := by_name.get(trigger):
            parts.append(template.format(prs=", ".join(refs)))
    for name, refs in flag.triggers:
        if name not in _KNOWN_TRIGGERS and refs:
            parts.append(f"PR activity ({name}): {', '.join(refs)}.")
    return parts


def _wake_action_prompt(by_name: Mapping[str, tuple[str, ...]]) -> str:
    has_outcomes = any(by_name.get(trigger) for trigger in _OUTCOME_TRIGGERS)
    has_actions = any(by_name.get(trigger) for trigger in _ACTION_TRIGGERS)
    if has_outcomes and has_actions:
        return (
            "Call pending_events to report the PR outcomes "
            "and address the active issues."
        )
    if has_outcomes:
        return "Call pending_events and report the PR outcomes."
    if has_actions:
        return "Call pending_events to inspect and address them."
    return "Call pending_events for details."


def _resolve_state_dir(state_dir: pathlib.Path | None) -> pathlib.Path:
    return ghark_state_dir() if state_dir is None else state_dir


def _session_file(
    session: str, suffix: str, state_dir: pathlib.Path | None = None
) -> pathlib.Path:
    return _resolve_state_dir(state_dir) / f"{validate_session_id(session)}{suffix}"


def _lease_file(session: str, *, state_dir: pathlib.Path | None = None) -> pathlib.Path:
    return _session_file(session, ".alive", state_dir)


def _waiter_file(
    session: str, *, state_dir: pathlib.Path | None = None
) -> pathlib.Path:
    return _session_file(session, ".waiter", state_dir)


def _write_lease(lock: TextIO, lease_pid: int, ancestors: Sequence[int]) -> None:
    payload = {
        "version": LEASE_VERSION,
        "pid": lease_pid,
        "ancestors": list(ancestors),
    }
    lock.seek(0)
    lock.truncate(0)
    lock.write(json.dumps(payload) + "\n")
    lock.flush()


def _clear_flag_quietly(session: str, directory: pathlib.Path) -> None:
    try:
        clear_flag(session, state_dir=directory)
    except OSError:
        logger.warning(
            "Could not clear wake flag for session %s on exit.",
            session,
            exc_info=True,
        )


def _sweep_entry(path: pathlib.Path, now: float, directory: pathlib.Path) -> None:
    is_state = path.name.endswith(".state.json")
    if not (path.suffix in _SWEEP_SUFFIXES or is_state):
        return
    if now - path.stat().st_mtime < ABANDONED_AGE:
        return
    if path.suffix in {".alive", ".waiter"}:
        with _exclusive(path) as held:
            if held:
                path.unlink()
        return
    if is_state or path.suffix == ".pending":
        session_id = path.name.removesuffix(".state.json") if is_state else path.stem
        if is_valid_session_id(session_id) and _session_is_active(
            session_id, now, state_dir=directory
        ):
            return
    path.unlink()


def _valid_pid(value: Any) -> int | None:
    return value if type(value) is int and value > 1 else None


def _resolve_pid(pid: int | None, label: str) -> int:
    raw_pid = os.getpid() if pid is None else pid
    resolved = _valid_pid(raw_pid)
    if resolved is None:
        raise ValueError(f"Invalid {label} PID: {raw_pid!r}")
    return resolved


def _parse_ascii_pid(token: str, *, min_pid: int = 2) -> int | None:
    if not (token.isascii() and token.isdigit()):
        return None
    pid = int(token)
    return pid if pid >= min_pid else None


def _session_is_active(session: str, now: float, *, state_dir: pathlib.Path) -> bool:
    if _leased(session, state_dir=state_dir):
        return True
    try:
        alive_stat = _lease_file(session, state_dir=state_dir).stat()
    except OSError:
        return False
    return now - alive_stat.st_mtime < ABANDONED_AGE


def _parse_triggers(raw_triggers: Any) -> tuple[tuple[str, tuple[str, ...]], ...]:
    if not isinstance(raw_triggers, dict):
        return ()
    parsed: list[tuple[str, tuple[str, ...]]] = []
    for key, value in raw_triggers.items():
        if not isinstance(key, str) or not isinstance(value, list):
            continue
        refs = tuple(item for item in value if isinstance(item, str) and item)
        if refs:
            parsed.append((key, refs))
    return tuple(parsed)


def _read_flag(
    session: str,
    *,
    expected_pid: int | None = None,
    state_dir: pathlib.Path | None = None,
) -> WakeFlag | None:
    """Read and validate ``session``'s ``.pending`` JSON flag, else ``None``."""
    expected = _valid_pid(expected_pid)
    if expected is None:
        return None
    try:
        payload = json.loads(
            pending_flag(session, state_dir=state_dir).read_text(encoding="utf-8")
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    version = payload.get("version")
    if type(version) is not int or version != FLAG_VERSION:
        return None
    lease_pid = _valid_pid(payload.get("lease_pid"))
    if lease_pid is None or lease_pid != expected:
        return None
    triggers = _parse_triggers(payload.get("triggers"))
    return WakeFlag(lease_pid=lease_pid, triggers=triggers) if triggers else None


def _served_session(
    session: str,
    claude: int | None,
    *,
    cached: str | None = None,
    state_dir: pathlib.Path | None = None,
) -> LiveLease | None:
    """The live server lease serving this session, if any."""
    directory = _resolve_state_dir(state_dir)
    if (own := _live_lease(session, state_dir=directory)) is not None:
        return own
    if claude is None:
        return None
    if cached is not None and cached != session:
        fallback = _live_lease(cached, state_dir=directory)
        if fallback is not None and claude in fallback.ancestors:
            return fallback
    return _scan_leases_for_ancestor(directory, claude)


def _scan_leases_for_ancestor(directory: pathlib.Path, claude: int) -> LiveLease | None:
    try:
        leases = sorted(directory.glob("*.alive"))
    except OSError:
        return None
    for lease_path in leases:
        if not is_valid_session_id(lease_path.stem):
            continue
        candidate = _live_lease(lease_path.stem, state_dir=directory)
        if candidate is not None and claude in candidate.ancestors:
            return candidate
    return None


def _parse_ancestors(text: str) -> tuple[int, ...]:
    pids = (_parse_ascii_pid(tok) for tok in text.split())
    return tuple(pid for pid in pids if pid is not None)


def _parse_lease(text: str) -> tuple[int | None, tuple[int, ...]]:
    """Parse versioned JSON or legacy line-per-PID ``.alive`` lease contents."""
    stripped = text.strip()
    if not stripped:
        return None, ()
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return None, _parse_ancestors(text)
    if not isinstance(payload, dict):
        return None, _parse_ancestors(text)
    version = payload.get("version")
    if type(version) is not int or version != LEASE_VERSION:
        return None, ()
    pid = _valid_pid(payload.get("pid"))
    raw_ancestors = payload.get("ancestors")
    ancestors = (
        tuple(a for a in raw_ancestors if _valid_pid(a) is not None)
        if isinstance(raw_ancestors, list)
        else ()
    )
    return pid, ancestors


def _live_lease(
    session: str, *, state_dir: pathlib.Path | None = None
) -> LiveLease | None:
    """Live server lease metadata for ``session``, or ``None`` if not held."""
    try:
        with _lease_file(session, state_dir=state_dir).open(encoding="utf-8") as lease:
            if _is_unlocked(lease):
                return None
            return _decode_live_lease(session, lease)
    except OSError:
        return None


def _is_unlocked(lease: TextIO) -> bool:
    try:
        fcntl.flock(lease, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _decode_live_lease(session: str, lease: TextIO) -> LiveLease:
    try:
        text = lease.read()
    except (OSError, UnicodeDecodeError):
        return LiveLease(session=session, pid=None, ancestors=())
    pid, ancestors = _parse_lease(text)
    return LiveLease(session=session, pid=pid, ancestors=ancestors)


def _parent_pid(pid: int) -> int:
    """``pid``'s parent, or 0 when ``ps`` cannot say."""
    try:
        # stdin is the MCP transport; the child must not inherit it.
        result = subprocess.run(
            ["ps", "-o", "ppid=", "-p", str(pid)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return 0
    return _parse_ascii_pid(result.stdout.strip(), min_pid=1) or 0


def _leased(session: str, *, state_dir: pathlib.Path | None = None) -> bool:
    """Whether a server holds this session's lease."""
    return _live_lease(session, state_dir=state_dir) is not None


@contextlib.contextmanager
def _exclusive(path: pathlib.Path, wait: float = 0) -> Iterator[TextIO | None]:
    """Hold an exclusive lock on ``path`` for the block; yield its handle if won."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as lock:
        yield lock if _lock(lock, time.monotonic() + wait) else None


def _lock(lock: TextIO, deadline: float) -> bool:
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)
        else:
            return True


DEFAULT_TIMEOUT = 86_400
MAX_MARGIN = 300
POLL_SECONDS = 2
SERVER_GRACE = 300
LEASE_WAIT = 10
ABANDONED_AGE = 30 * 86_400
WAKE = 2
QUIET = 0
ANCESTOR_DEPTH = 2
_SWEEP_SUFFIXES = frozenset({".alive", ".waiter", ".pending", ".tmp", ".wake"})
_TRIGGER_SPECS: tuple[tuple[WakeTrigger, str], ...] = (
    (WakeTrigger.MERGED, "Merged PRs: {prs}."),
    (WakeTrigger.CLOSED, "PRs closed without merging: {prs}."),
    (WakeTrigger.CI_FAILURE, "CI checks failed on {prs}."),
    (WakeTrigger.CONFLICT, "Merge conflicts detected on {prs}."),
    (WakeTrigger.COMMENT_EDITED, "Reviewer edited comments on {prs}."),
    (WakeTrigger.APPROVED, "Approved PRs: {prs}."),
    (WakeTrigger.CI_SUCCESS, "CI checks passed on {prs}."),
    (WakeTrigger.BEHIND, "PRs behind base branch: {prs}."),
    (WakeTrigger.REOPENED, "Reopened PRs: {prs}."),
    (WakeTrigger.REVIEW_REQUESTED, "Review requested on {prs}."),
    (WakeTrigger.READY_FOR_REVIEW, "Marked ready for review: {prs}."),
    (WakeTrigger.LABELED, "Labeled PRs: {prs}."),
)
_KNOWN_TRIGGERS = frozenset(
    {WakeTrigger.REVIEW, *(trigger for trigger, _ in _TRIGGER_SPECS)}
)
_OUTCOME_TRIGGERS = (WakeTrigger.MERGED, WakeTrigger.CLOSED)
_ACTION_TRIGGERS = (
    WakeTrigger.CI_FAILURE,
    WakeTrigger.CONFLICT,
    WakeTrigger.COMMENT_EDITED,
)
