"""Wake an idle Claude Code session on review requests, merges, or closes.

Three files per Claude Code session, in the state directory, carry the
protocol between the server and the waiter:

- ``<session>.alive`` is locked by the session's server for its whole life.
  The kernel releases the lock however the server dies. It lists the server's
  parent and grandparent process IDs, one of which is Claude Code's.
- ``<session>.pending`` names PRs with unread review requests, merges, or
  closes. The server raises it after a poll and lowers it on drain. Activity
  that arrives while nothing waits is still flagged when a waiter starts.
- ``<session>.waiter`` is locked by the one waiter allowed per session.

The waiter runs as a Claude Code ``asyncRewake`` hook, armed at session start
and again after every ``pending_events`` call. It exits with status 2 when the
flag is raised under a live server, which wakes Claude even when the session is
idle. It trusts the flag only while the lease is held: a flag left by a dead
server names events that died with it. Hooks are short-lived processes, so this
module uses the standard library only.

A session's ID can change under a running server: ``/resume`` inside Claude
Code switches the conversation without restarting MCP servers, and the hooks
then carry the resumed ID while the server keeps the one it started with. A
waiter that finds no lease under its own ID therefore falls back to the lease
of the server whose ancestors include its Claude Code process, ``CLAUDE_PID``,
caching that fallback lease until it drops, and watches that server's flag.
"""

import contextlib
import fcntl
import json
import logging
import math
import os
import pathlib
import re
import subprocess
import sys
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import Any, TextIO

from .models import ActivityKind, PullRequestRef

__all__ = [
    "claude_session_id",
    "claude_pid",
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
]

logger = logging.getLogger("ghark")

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

#: Session IDs name files, so only these characters are accepted.
_SESSION_ID = re.compile(r"[\w-]{1,128}")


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


def wait(session: str, deadline: float, claude: int | None = None) -> str | None:
    """Block until this session should wake; return what to tell Claude.

    Return ``None`` at once when another waiter holds this session, and
    ``None`` once no server has held the lease for ``SERVER_GRACE`` seconds.

    :param session: The Claude Code session ID from the hook.
    :param deadline: ``time.monotonic()`` value at which to wake regardless.
    :param claude: Claude Code's process ID, which finds this session's server
        when the server knows the session by an earlier ID.
    """
    with _exclusive(_waiter_file(session)) as held:
        if not held:
            return None
        last_served = time.monotonic()
        cached: str | None = None
        while True:
            now = time.monotonic()
            activity = None
            served = _served_session(session, claude, cached=cached)
            cached = served
            if served is not None:
                last_served = now
                activity = _flag_text(served)
            if now - last_served >= SERVER_GRACE:
                return None
            message = wake_message(activity, overdue=now >= deadline)
            if message is not None:
                return message
            time.sleep(POLL_SECONDS)


def wake_message(activity: str | None, overdue: bool) -> str | None:
    """What to tell Claude, or ``None`` to keep waiting.

    :param activity: The flag's contents, or ``None`` when nothing is flagged.
    :param overdue: Whether the hook is about to reach its timeout.
    """
    requests: list[str] = []
    outcomes: list[str] = []
    for line in (activity or "").splitlines():
        kind, _, prs = line.partition(": ")
        if kind == ActivityKind.MERGED:
            outcomes.append(f"Merged PRs: {prs}.")
        elif kind == ActivityKind.CLOSED:
            outcomes.append(f"PRs closed without merging: {prs}.")
        elif line:
            requests.append(line)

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
    if isinstance(session, str) and _SESSION_ID.fullmatch(session):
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
def server_lease(session: str, ancestors: Sequence[int] = ()) -> Iterator[bool]:
    """Hold this session's lease while serving, after lowering a stale flag.

    The flag is lowered before the lease is taken, so a waiter never trusts a
    flag left by an earlier server. An earlier server that is still exiting
    gets ``LEASE_WAIT`` seconds to let go; past that the server runs without
    the lease, and waiters treat it as absent without touching the live
    server's flag. Yields whether this server won the lease.

    :param ancestors: The server's ancestor process IDs, written into the lease
        so a waiter whose session ID has changed can still find it.
    """
    if not _leased(session):
        clear_flag(session)
    lease = _lease_file(session)
    with _exclusive(lease, wait=LEASE_WAIT) as lock:
        if lock is not None:
            clear_flag(session)
            lock.seek(0)
            lock.truncate()
            lock.write("".join(f"{pid}\n" for pid in ancestors))
            lock.flush()
        else:
            logger.warning("Another ghark server holds session %s.", session)
        try:
            yield lock is not None
        finally:
            if lock is not None:
                clear_flag(session)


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
    prs: Iterable[PullRequestRef],
    *,
    merged: Iterable[PullRequestRef] = (),
    closed: Iterable[PullRequestRef] = (),
) -> None:
    """Flag unread review requests and PR outcomes for this session's waiter.

    Keep the original unprefixed PR list for review requests. Merge and close
    lists follow on separate lines labeled by event kind. The write is atomic.
    """
    lines = []
    for prefix, refs in (
        ("", prs),
        (f"{ActivityKind.MERGED}: ", merged),
        (f"{ActivityKind.CLOSED}: ", closed),
    ):
        pr_list = ", ".join(map(str, refs))
        if pr_list:
            lines.append(f"{prefix}{pr_list}")

    flag = pending_flag(session)
    flag.parent.mkdir(parents=True, exist_ok=True)
    staging = flag.with_suffix(".tmp")
    try:
        staging.write_text("\n".join(lines) + "\n")
        staging.replace(flag)
    finally:
        staging.unlink(missing_ok=True)


def clear_flag(session: str) -> None:
    """Lower this session's flag; ``pending_events`` has drained the queue."""
    pending_flag(session).unlink(missing_ok=True)


def sweep_state(now: float) -> None:
    """Delete state files abandoned by sessions that ended long ago.

    A file is abandoned when it is older than ``ABANDONED_AGE`` and, if it is a
    lock, unlocked. Persisted ``<session>.state.json`` files, staging ``.tmp``
    files, and legacy ``<pid>.wake`` files go the same way.

    :param now: ``time.time()`` value to measure age from.
    """
    try:
        entries = list(ghark_state_dir().iterdir())
    except OSError:
        return
    for path in entries:
        if not (
            path.suffix in {".alive", ".waiter", ".pending", ".tmp", ".wake"}
            or path.name.endswith(".state.json")
        ):
            continue
        with contextlib.suppress(OSError):
            if now - path.stat().st_mtime < ABANDONED_AGE:
                continue
            if path.suffix in {".alive", ".waiter"}:
                with _exclusive(path) as held:
                    if held:
                        path.unlink()
            else:
                path.unlink()


# --- Files and environment ----------------------------------------------------


def pending_flag(session: str) -> pathlib.Path:
    """Flag for this session's unread review requests, merges, or closes."""
    return ghark_state_dir() / f"{session}.pending"


def claude_session_id(environ: Mapping[str, str] = os.environ) -> str | None:
    """The Claude Code session ID that Claude Code sets in its children's env.

    An ID that could not safely name a file counts as absent.
    """
    session = environ.get("CLAUDE_CODE_SESSION_ID", "")
    return session if _SESSION_ID.fullmatch(session) else None


def claude_pid(environ: Mapping[str, str] = os.environ) -> int | None:
    """Claude Code's process ID, which Claude Code sets in its hooks' env."""
    pid = environ.get("CLAUDE_PID", "")
    return int(pid) if pid.isdigit() and int(pid) > 1 else None


def ghark_state_dir() -> pathlib.Path:
    """Directory for the log and the per-session wake files."""
    state = os.environ.get("XDG_STATE_HOME") or pathlib.Path.home() / ".local/state"
    return pathlib.Path(state) / "ghark"


def _lease_file(session: str) -> pathlib.Path:
    return ghark_state_dir() / f"{session}.alive"


def _waiter_file(session: str) -> pathlib.Path:
    return ghark_state_dir() / f"{session}.waiter"


def _flag_text(session: str) -> str | None:
    try:
        return pending_flag(session).read_text().strip()
    except FileNotFoundError:
        return None


def _served_session(
    session: str, claude: int | None, *, cached: str | None = None
) -> str | None:
    """The session ID under which a live server serves this session, if any.

    Prefer the hook's own ID, then a still-leased cached fallback ID whose
    ancestors still include ``claude``. Failing both, scan for a leased server
    that descends from ``claude``.
    """
    if _leased(session):
        return session
    if claude is None:
        return None
    if cached is not None and cached != session:
        ancestors = _live_lease_ancestors(cached)
        if ancestors is not None and claude in ancestors:
            return cached
    try:
        leases = sorted(ghark_state_dir().glob("*.alive"))
    except OSError:
        return None
    for lease in leases:
        if not _SESSION_ID.fullmatch(lease.stem):
            continue
        ancestors = _live_lease_ancestors(lease.stem)
        if ancestors is not None and claude in ancestors:
            return lease.stem
    return None


def _parse_ancestors(text: str) -> tuple[int, ...]:
    return tuple(int(tok) for tok in text.split() if tok.isdigit())


def _live_lease_ancestors(session: str) -> tuple[int, ...] | None:
    """Ancestor IDs from a live server's lease, or ``None`` if not held."""
    try:
        with _lease_file(session).open() as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                try:
                    text = lease.read()
                except (OSError, UnicodeDecodeError):
                    return ()
                return _parse_ancestors(text)
            return None
    except OSError:
        return None


def _lease_ancestors(lease: pathlib.Path) -> tuple[int, ...]:
    """The ancestor IDs a server wrote into its lease; empty if unreadable."""
    try:
        text = lease.read_text()
    except (OSError, UnicodeDecodeError):
        return ()
    return _parse_ancestors(text)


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
    return int(parent) if parent.isdigit() else 0


def _leased(session: str) -> bool:
    """Whether a server holds this session's lease."""
    return _live_lease_ancestors(session) is not None


@contextlib.contextmanager
def _exclusive(path: pathlib.Path, wait: float = 0) -> Iterator[TextIO | None]:
    """Hold an exclusive lock on ``path`` for the block; yield its handle if won.

    :param wait: Seconds to keep trying before giving up.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as lock:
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
