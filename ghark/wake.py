"""Wake an idle Claude Code session on review requests, merges, or closes.

Three files per Claude Code session, in the state directory, carry the
protocol between the server and the waiter:

- ``<session>.alive`` is locked by the session's server for its whole life.
  The kernel releases the lock however the server dies. It stores versioned
  JSON with the server's process ID and its parent and grandparent process IDs,
  one of which is Claude Code's.
- ``<session>.pending`` stores versioned JSON naming the server's ``lease_pid``
  and PRs with unread review requests, merges, or closes grouped by trigger.
  The server raises it after a poll and lowers it on drain. Activity that
  arrives while nothing waits is still flagged when a waiter starts.
- ``<session>.waiter`` is locked by the one waiter allowed per session.

The waiter runs as a Claude Code ``asyncRewake`` hook, armed at session start
and again after every ``pending_events`` call. It exits with status 2 when the
flag is raised under a live server whose ``pid`` matches the flag's
``lease_pid``, which wakes Claude even when the session is idle. It trusts the
flag only while the matching lease is held: a flag left by a dead or older
server names events that died with it. Hooks are short-lived processes, so this
module imports only the standard library and ``ghark.models``.

A session's ID can change under a running server: ``/resume`` inside Claude
Code switches the conversation without restarting MCP servers, and the hooks
then carry the resumed ID while the server keeps the one it started with. A
waiter that finds no lease under its own ID therefore falls back to the lease
of the server whose ancestors include its Claude Code process, ``CLAUDE_PID``,
caching that fallback lease until it drops, and watches that server's flag.
"""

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

from .models import PullRequestRef, is_valid_session_id, validate_session_id

__all__ = [
    "FLAG_VERSION",
    "LEASE_VERSION",
    "WakeFlag",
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

#: Schema version written into ``<session>.pending`` wake flags.
FLAG_VERSION = 1
#: Schema version written into ``<session>.alive`` server leases.
LEASE_VERSION = 1

#: The hook ``timeout``, in seconds, that the README's settings use.
DEFAULT_TIMEOUT = 86_400
#: Most of a hook's timeout that the waiter leaves for ``uv`` to start it.
MAX_MARGIN = 300
#: How often the waiter looks at the flag and the lease, in seconds.
POLL_SECONDS = 2
#: How long the waiter outlives a server that is gone, in seconds. It covers a
#: server restart; past it the session is presumed over.
SERVER_GRACE = 300
#: How long the server waits for an earlier server's lease, in seconds.
LEASE_WAIT = 10
#: Age, in seconds, after which an unlocked state file is presumed abandoned.
ABANDONED_AGE = 30 * 86_400

#: Exit status that makes an ``asyncRewake`` hook wake Claude.
WAKE = 2
#: Exit status of a waiter that has nothing to say; Claude Code stays quiet.
QUIET = 0

#: How many generations above the server to record: ``uv`` and Claude Code, or
#: Claude Code alone. Deeper ancestors would match an outer Claude Code that
#: launched this one from a shell.
ANCESTOR_DEPTH = 2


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


@dataclasses.dataclass(frozen=True, slots=True)
class _LiveLease:
    session: str
    pid: int | None
    ancestors: tuple[int, ...]


# --- The waiter ---------------------------------------------------------------


def wake_hook() -> None:
    """Run the waiter as an ``asyncRewake`` hook and exit with its status.

    The optional argument is the hook's ``timeout`` in seconds. The waiter
    wakes Claude shortly before it, because a hook killed at its timeout is
    discarded silently and nothing would arm the next one.
    """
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

    :param session: The Claude Code session ID from the hook.
    :param deadline: ``time.monotonic()`` value at which to wake regardless.
    :param claude: Claude Code's process ID, which finds this session's server
        when the server knows the session by an earlier ID.
    :param state_dir: State directory override; defaults to
        ``ghark_state_dir()``.
    """
    directory = _resolve_state_dir(state_dir)
    with _exclusive(_waiter_file(session, state_dir=directory)) as held:
        if not held:
            return None
        last_served = time.monotonic()
        cached: str | None = None
        while True:
            now = time.monotonic()
            flag: WakeFlag | None = None
            served = _served_session(
                session, claude, cached=cached, state_dir=directory
            )
            cached = served.session if served is not None else None
            if served is not None:
                last_served = now
                flag = _read_flag(
                    served.session, expected_pid=served.pid, state_dir=directory
                )
            if now - last_served >= SERVER_GRACE:
                return None
            message = wake_message(flag, overdue=now >= deadline)
            if message is not None:
                return message
            time.sleep(POLL_SECONDS)


def wake_message(flag: WakeFlag | None, overdue: bool) -> str | None:
    """What to tell Claude, or ``None`` to keep waiting.

    :param flag: The decoded wake flag, or ``None`` when nothing is flagged.
    :param overdue: Whether the hook is about to reach its timeout.
    """
    requests = flag.prs("review") if flag is not None else ()
    merged = flag.prs("merged") if flag is not None else ()
    closed = flag.prs("closed") if flag is not None else ()

    outcomes: list[str] = []
    if merged:
        outcomes.append(f"Merged PRs: {', '.join(merged)}.")
    if closed:
        outcomes.append(f"PRs closed without merging: {', '.join(closed)}.")

    if outcomes:
        message = (
            f"ghark: {' '.join(outcomes)} "
            "Call pending_events and report the PR outcomes."
        )
        if requests:
            message += f" Address the review requests on {', '.join(requests)}."
        return message
    if requests:
        return (
            f"ghark: the reviewer left review requests on {', '.join(requests)}. "
            "Call pending_events and address them."
        )
    if overdue:
        return (
            "ghark: the review watch is about to time out. Call pending_events "
            "to re-arm it, and address any review requests."
        )
    return None


def wake_after(timeout: float) -> float:
    """Seconds the waiter may wait under a hook ``timeout``.

    The margin is a tenth of the timeout, at most ``MAX_MARGIN``, so a short
    timeout still waits most of its length instead of waking at once.
    """
    return timeout - min(MAX_MARGIN, timeout / 10)


def hook_session_id(event: Any, environ: Mapping[str, str]) -> str | None:
    """The session ID from the hook input, else from the environment.

    :param event: The decoded hook input, which may be malformed.
    """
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
    """Hold this session's lease while serving, after lowering a stale flag.

    Any stale flag is cleared once the exclusive lease lock is acquired, before
    recording this server's PID; waiters require ``lease_pid`` to match the
    live lease, so they never trust a stale flag from an earlier server. An
    earlier server that is still exiting gets ``LEASE_WAIT`` seconds to let go;
    past that the server runs without the lease, and waiters treat it as absent
    without touching the live server's flag. Yields whether this server won the
    lease.

    :param ancestors: The server's ancestor process IDs, written into the lease
        so a waiter whose session ID has changed can still find it.
    :param pid: The server process ID to record in the lease; defaults to
        ``os.getpid()``.
    :param state_dir: State directory override; defaults to
        ``ghark_state_dir()``.
    """
    validate_session_id(session)
    raw_pid = os.getpid() if pid is None else pid
    lease_pid = _valid_pid(raw_pid)
    if lease_pid is None:
        raise ValueError(f"Invalid server PID: {raw_pid!r}")
    directory = _resolve_state_dir(state_dir)
    lease = _lease_file(session, state_dir=directory)
    with _exclusive(lease, wait=LEASE_WAIT) as lock:
        if lock is not None:
            clear_flag(session, state_dir=directory)
            payload = {
                "version": LEASE_VERSION,
                "pid": lease_pid,
                "ancestors": list(ancestors),
            }
            lock.seek(0)
            lock.truncate(0)
            lock.write(json.dumps(payload) + "\n")
            lock.flush()
        else:
            logger.warning("Another ghark server holds session %s.", session)
        try:
            yield lock is not None
        finally:
            if lock is not None:
                try:
                    clear_flag(session, state_dir=directory)
                except OSError:
                    logger.warning(
                        "Could not clear wake flag for session %s on exit.",
                        session,
                        exc_info=True,
                    )


def server_ancestors() -> tuple[int, ...]:
    """This process's parent and grandparent IDs, nearest first.

    The chain stops early at ``init`` or when ``ps`` cannot answer.
    """
    ancestors = []
    pid = os.getppid()
    while pid > 1 and len(ancestors) < ANCESTOR_DEPTH:
        ancestors.append(pid)
        pid = _parent_pid(pid)
    return tuple(ancestors)


def raise_flag(
    session: str,
    prs: Iterable[PullRequestRef] = (),
    *,
    merged: Iterable[PullRequestRef] = (),
    closed: Iterable[PullRequestRef] = (),
    lease_pid: int | None = None,
    state_dir: pathlib.Path | None = None,
) -> None:
    """Flag unread review requests and PR outcomes for this session's waiter.

    Writes a versioned JSON payload with ``lease_pid`` and non-empty trigger
    lists atomically.
    """
    validate_session_id(session)
    raw_pid = os.getpid() if lease_pid is None else lease_pid
    resolved_pid = _valid_pid(raw_pid)
    if resolved_pid is None:
        raise ValueError(f"Invalid lease PID: {raw_pid!r}")

    triggers: dict[str, list[str]] = {}
    for name, refs in (
        ("review", prs),
        ("merged", merged),
        ("closed", closed),
    ):
        pr_list = [str(pr) for pr in refs]
        if pr_list:
            triggers[name] = pr_list
    if not triggers:
        raise ValueError("At least one PR trigger is required to raise a wake flag.")

    payload = {
        "version": FLAG_VERSION,
        "lease_pid": resolved_pid,
        "triggers": triggers,
    }
    flag = pending_flag(session, state_dir=state_dir)
    write_text_atomic(flag, json.dumps(payload) + "\n")


def clear_flag(session: str, *, state_dir: pathlib.Path | None = None) -> None:
    """Lower this session's flag; ``pending_events`` has drained the queue."""
    pending_flag(session, state_dir=state_dir).unlink(missing_ok=True)


def sweep_state(now: float, *, state_dir: pathlib.Path | None = None) -> None:
    """Delete state files abandoned by sessions that ended long ago.

    A file is abandoned when it is older than ``ABANDONED_AGE`` and, if it is a
    lock, unlocked. Persisted ``<session>.state.json`` and ``<session>.pending``
    files are preserved while their session lease is held or recently active.
    Staging ``.tmp`` files and legacy ``<pid>.wake`` files go the same way.

    :param now: ``time.time()`` value to measure age from.
    :param state_dir: State directory override; defaults to
        ``ghark_state_dir()``.
    """
    directory = _resolve_state_dir(state_dir)
    try:
        entries = list(directory.iterdir())
    except OSError:
        return
    for path in entries:
        is_state = path.name.endswith(".state.json")
        if not (
            path.suffix in {".alive", ".waiter", ".pending", ".tmp", ".wake"}
            or is_state
        ):
            continue
        with contextlib.suppress(OSError):
            if now - path.stat().st_mtime < ABANDONED_AGE:
                continue
            if path.suffix in {".alive", ".waiter"}:
                with _exclusive(path) as held:
                    if held:
                        path.unlink()
            elif is_state or path.suffix == ".pending":
                session_id = (
                    path.name.removesuffix(".state.json") if is_state else path.stem
                )
                if is_valid_session_id(session_id) and _session_is_active(
                    session_id, now, state_dir=directory
                ):
                    continue
                path.unlink()
            else:
                path.unlink()


# --- Files and environment ----------------------------------------------------


def pending_flag(
    session: str, *, state_dir: pathlib.Path | None = None
) -> pathlib.Path:
    """Flag for this session's unread review requests, merges, or closes."""
    return _resolve_state_dir(state_dir) / f"{validate_session_id(session)}.pending"


def claude_session_id(environ: Mapping[str, str] = os.environ) -> str | None:
    """The Claude Code session ID that Claude Code sets in its children's env.

    An ID that could not safely name a file counts as absent.
    """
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


def _resolve_state_dir(state_dir: pathlib.Path | None) -> pathlib.Path:
    return ghark_state_dir() if state_dir is None else state_dir


def _lease_file(session: str, *, state_dir: pathlib.Path | None = None) -> pathlib.Path:
    return _resolve_state_dir(state_dir) / f"{validate_session_id(session)}.alive"


def _waiter_file(
    session: str, *, state_dir: pathlib.Path | None = None
) -> pathlib.Path:
    return _resolve_state_dir(state_dir) / f"{validate_session_id(session)}.waiter"


def _valid_pid(value: Any) -> int | None:
    return value if type(value) is int and value > 1 else None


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
    flag_path = pending_flag(session, state_dir=state_dir)
    expected = _valid_pid(expected_pid)
    if expected is None:
        return None
    try:
        payload = json.loads(flag_path.read_text(encoding="utf-8"))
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
    if not triggers:
        return None
    return WakeFlag(lease_pid=lease_pid, triggers=triggers)


def _served_session(
    session: str,
    claude: int | None,
    *,
    cached: str | None = None,
    state_dir: pathlib.Path | None = None,
) -> _LiveLease | None:
    """The live server lease serving this session, if any.

    Prefer the hook's own ID, then a still-leased cached fallback ID whose
    ancestors still include ``claude``. Failing both, scan for a leased server
    that descends from ``claude``.
    """
    directory = _resolve_state_dir(state_dir)
    own = _live_lease(session, state_dir=directory)
    if own is not None:
        return own
    if claude is None:
        return None
    if cached is not None and cached != session:
        fallback = _live_lease(cached, state_dir=directory)
        if fallback is not None and claude in fallback.ancestors:
            return fallback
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
    if isinstance(raw_ancestors, list):
        ancestors = tuple(
            ancestor for ancestor in raw_ancestors if _valid_pid(ancestor) is not None
        )
    else:
        ancestors = ()
    return pid, ancestors


def _live_lease(
    session: str, *, state_dir: pathlib.Path | None = None
) -> _LiveLease | None:
    """Live server lease metadata for ``session``, or ``None`` if not held."""
    try:
        with _lease_file(session, state_dir=state_dir).open(encoding="utf-8") as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                try:
                    text = lease.read()
                except (OSError, UnicodeDecodeError):
                    return _LiveLease(session=session, pid=None, ancestors=())
                pid, ancestors = _parse_lease(text)
                return _LiveLease(session=session, pid=pid, ancestors=ancestors)
            return None
    except OSError:
        return None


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
    parent = result.stdout.strip()
    return _parse_ascii_pid(parent, min_pid=1) or 0


def _leased(session: str, *, state_dir: pathlib.Path | None = None) -> bool:
    """Whether a server holds this session's lease."""
    return _live_lease(session, state_dir=state_dir) is not None


@contextlib.contextmanager
def _exclusive(path: pathlib.Path, wait: float = 0) -> Iterator[TextIO | None]:
    """Hold an exclusive lock on ``path`` for the block; yield its handle if won.

    :param wait: Seconds to keep trying before giving up.
    """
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
