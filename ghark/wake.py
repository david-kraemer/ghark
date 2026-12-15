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

import contextlib
import dataclasses
import enum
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
from collections.abc import Generator, Iterable, Mapping, Sequence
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
    legacy: bool = False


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
    directory = state_dir or ghark_state_dir()
    with _exclusive(_session_file(session, ".waiter", directory)) as held:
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
                    served.session,
                    expected_pid=served.pid,
                    allow_legacy=served.legacy,
                    state_dir=directory,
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
) -> Generator[bool]:
    """Hold this session's lease while serving, after lowering a stale flag."""
    validate_session_id(session)
    lease_pid = _resolve_pid(pid, "server")
    directory = state_dir or ghark_state_dir()
    lease_path = _session_file(session, ".alive", directory)
    with _exclusive(lease_path, wait=LEASE_WAIT) as lock:
        if lock is None:
            logger.warning("Another ghark server holds session %s.", session)
            yield False
            return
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
        try:
            yield True
        finally:
            try:
                clear_flag(session, state_dir=directory)
            except OSError:
                logger.warning(
                    "Could not clear wake flag for session %s on exit.",
                    session,
                    exc_info=True,
                )


def server_ancestors() -> tuple[int, ...]:
    """This process's ancestor PIDs up to ``ANCESTOR_DEPTH``, nearest first."""
    ancestors: list[int] = []
    seen = {os.getpid()}
    pid = os.getppid()
    while pid > 1 and pid not in seen and len(ancestors) < ANCESTOR_DEPTH:
        seen.add(pid)
        ancestors.append(pid)
        pid = _parent_pid(pid)
    return tuple(ancestors)


def raise_flag[K: str](
    session: str,
    triggers: Mapping[K, Iterable[PullRequestRef]],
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
    directory = state_dir or ghark_state_dir()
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
    directory = state_dir or ghark_state_dir()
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
        staging_path.replace(path)
    finally:
        if staging_path is not None:
            with contextlib.suppress(OSError):
                staging_path.unlink(missing_ok=True)


# --- Internal lease, lock, and state helpers ----------------------------------


def _format_wake_flag(flag: WakeFlag) -> str | None:
    by_name = dict(flag.triggers)
    requests = by_name.get(WakeTrigger.REVIEW)
    parts: list[str] = []
    kinds: set[_TriggerKind] = set()
    for trigger, spec in _TRIGGER_SPECS.items():
        if spec.kind is _TriggerKind.REVIEW or not (refs := by_name.get(trigger)):
            continue
        parts.append(spec.template.format(prs=", ".join(refs)))
        kinds.add(spec.kind)
    parts.extend(
        f"PR activity ({name}): {', '.join(refs)}."
        for name, refs in flag.triggers
        if refs and name not in _TRIGGER_SPECS
    )
    if not parts:
        if not requests:
            return None
        intro = _TRIGGER_SPECS[WakeTrigger.REVIEW].template.format(
            prs=", ".join(requests)
        )
        return f"ghark: {intro} Call pending_events and address them."
    cta = _ACTION_PROMPTS[(_TriggerKind.OUTCOME in kinds, _TriggerKind.ACTION in kinds)]
    suffix = (
        f" Address the review requests on {', '.join(requests)}." if requests else ""
    )
    return f"ghark: {' '.join(parts)} {cta}{suffix}"


def _session_file(
    session: str, suffix: str, state_dir: pathlib.Path | None = None
) -> pathlib.Path:
    return (state_dir or ghark_state_dir()) / f"{validate_session_id(session)}{suffix}"


def _sweep_entry(path: pathlib.Path, now: float, directory: pathlib.Path) -> None:
    is_state = path.name.endswith(".state.json")
    if not (path.suffix in _SWEEP_SUFFIXES or is_state):
        return
    if now - path.stat().st_mtime < ABANDONED_AGE:
        return
    if path.suffix in {".alive", ".waiter"}:
        with _exclusive(path) as held:
            if (
                held is not None
                and now - os.fstat(held.fileno()).st_mtime >= ABANDONED_AGE
            ):
                path.unlink(missing_ok=True)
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
    if _live_lease(session, state_dir=state_dir) is not None:
        return True
    try:
        alive_stat = _session_file(session, ".alive", state_dir).stat()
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
    allow_legacy: bool = False,
    state_dir: pathlib.Path | None = None,
) -> WakeFlag | None:
    """Read and validate ``session``'s ``.pending`` flag, else ``None``."""
    expected = _valid_pid(expected_pid)
    if expected is None and not allow_legacy:
        return None
    try:
        raw = pending_flag(session, state_dir=state_dir).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    if expected is None:
        return _parse_legacy_flag(raw)
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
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


def _parse_legacy_flag(raw: str) -> WakeFlag | None:
    """Parse a pre-JSON plain-text ``.pending`` flag for a live legacy server."""
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        parsed_json = json.loads(stripped)
    except json.JSONDecodeError:
        parsed_json = None
    if isinstance(parsed_json, (dict, list)):
        return None
    grouped: dict[str, list[str]] = {}
    for line in raw.splitlines():
        text = line.strip()
        if not text:
            continue
        kind, sep, rest = text.partition(": ")
        if sep and kind in _LEGACY_FLAG_PREFIXES:
            trigger, pr_csv = kind, rest
        else:
            trigger, pr_csv = str(WakeTrigger.REVIEW), text
        refs = [ref for part in pr_csv.split(",") if (ref := part.strip())]
        if refs:
            bucket = grouped.setdefault(trigger, [])
            bucket.extend(ref for ref in refs if ref not in bucket)
    triggers = tuple((name, tuple(refs)) for name, refs in grouped.items())
    return WakeFlag(lease_pid=None, triggers=triggers) if triggers else None


def _served_session(
    session: str,
    claude: int | None,
    *,
    cached: str | None = None,
    state_dir: pathlib.Path | None = None,
) -> LiveLease | None:
    """The live server lease serving this session, if any."""
    directory = state_dir or ghark_state_dir()
    if (own := _live_lease(session, state_dir=directory)) is not None:
        return own
    if claude is None:
        return None
    if cached is not None and cached != session:
        fallback = _live_lease(cached, state_dir=directory)
        if fallback is not None and claude in fallback.ancestors:
            return fallback
    matches = [
        lease
        for lease in active_leases(state_dir=directory)
        if claude in lease.ancestors
    ]
    if not matches:
        return None
    return min(matches, key=lambda lease: lease.ancestors.index(claude))


def _parse_lease(text: str) -> tuple[int | None, tuple[int, ...]]:
    """Parse versioned JSON or legacy line-per-PID ``.alive`` lease contents."""
    stripped = text.strip()
    if not stripped:
        return None, ()
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        payload = None
    if not isinstance(payload, dict):
        pids = (_parse_ascii_pid(tok) for tok in text.split())
        return None, tuple(pid for pid in pids if pid is not None)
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
        lease = _session_file(session, ".alive", state_dir).open(encoding="utf-8")
    except OSError:
        return None
    with lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return None
        except BlockingIOError:
            pass
        except OSError:
            return None
        try:
            text = lease.read()
        except (OSError, UnicodeDecodeError):
            return LiveLease(session=session, pid=None, ancestors=())
    pid, ancestors = _parse_lease(text)
    legacy = _is_legacy_lease_text(text, pid, ancestors)
    return LiveLease(session=session, pid=pid, ancestors=ancestors, legacy=legacy)


def _is_legacy_lease_text(
    text: str, pid: int | None, ancestors: tuple[int, ...]
) -> bool:
    if pid is not None or not ancestors:
        return False
    tokens = text.split()
    return bool(tokens) and len(tokens) == len(ancestors)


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


@contextlib.contextmanager
def _exclusive(path: pathlib.Path, wait: float = 0) -> Generator[TextIO | None]:
    """Hold an exclusive lock on ``path`` for the block; yield its handle if won."""
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + wait
    for _ in range(_MAX_LOCK_RETRIES):
        lock = path.open("a+", encoding="utf-8")
        if not _lock(lock, deadline):
            lock.close()
            yield None
            return
        if _same_inode(lock, path):
            try:
                yield lock
            finally:
                lock.close()
            return
        lock.close()
    yield None


def _same_inode(lock: TextIO, path: pathlib.Path) -> bool:
    try:
        fd_stat = os.fstat(lock.fileno())
        path_stat = path.stat()
    except OSError:
        return False
    return (fd_stat.st_dev, fd_stat.st_ino) == (path_stat.st_dev, path_stat.st_ino)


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


class _TriggerKind(enum.StrEnum):
    REVIEW = "review"
    OUTCOME = "outcome"
    ACTION = "action"
    INFO = "info"


@dataclasses.dataclass(frozen=True, slots=True)
class _TriggerSpec:
    template: str
    kind: _TriggerKind = _TriggerKind.INFO


DEFAULT_TIMEOUT = 86_400
MAX_MARGIN = 300
POLL_SECONDS = 2
SERVER_GRACE = 300
LEASE_WAIT = 10
ABANDONED_AGE = 30 * 86_400
WAKE = 2
QUIET = 0
ANCESTOR_DEPTH = 6
_MAX_LOCK_RETRIES = 8
_SWEEP_SUFFIXES = frozenset({".alive", ".waiter", ".pending", ".tmp", ".wake"})
_LEGACY_FLAG_PREFIXES = frozenset({str(WakeTrigger.MERGED), str(WakeTrigger.CLOSED)})
_TRIGGER_SPECS: dict[WakeTrigger, _TriggerSpec] = {
    WakeTrigger.REVIEW: _TriggerSpec(
        "the reviewer left review requests on {prs}.", _TriggerKind.REVIEW
    ),
    WakeTrigger.MERGED: _TriggerSpec("Merged PRs: {prs}.", _TriggerKind.OUTCOME),
    WakeTrigger.CLOSED: _TriggerSpec(
        "PRs closed without merging: {prs}.", _TriggerKind.OUTCOME
    ),
    WakeTrigger.CI_FAILURE: _TriggerSpec(
        "CI checks failed on {prs}.", _TriggerKind.ACTION
    ),
    WakeTrigger.CONFLICT: _TriggerSpec(
        "Merge conflicts detected on {prs}.", _TriggerKind.ACTION
    ),
    WakeTrigger.COMMENT_EDITED: _TriggerSpec(
        "Reviewer edited comments on {prs}.", _TriggerKind.ACTION
    ),
    WakeTrigger.APPROVED: _TriggerSpec("Approved PRs: {prs}."),
    WakeTrigger.CI_SUCCESS: _TriggerSpec("CI checks passed on {prs}."),
    WakeTrigger.BEHIND: _TriggerSpec("PRs behind base branch: {prs}."),
    WakeTrigger.REOPENED: _TriggerSpec("Reopened PRs: {prs}."),
    WakeTrigger.REVIEW_REQUESTED: _TriggerSpec("Review requested on {prs}."),
    WakeTrigger.READY_FOR_REVIEW: _TriggerSpec("Marked ready for review: {prs}."),
    WakeTrigger.LABELED: _TriggerSpec("Labeled PRs: {prs}."),
}
_ACTION_PROMPTS: dict[tuple[bool, bool], str] = {
    (True, True): (
        "Call pending_events to report the PR outcomes and address the active issues."
    ),
    (True, False): "Call pending_events and report the PR outcomes.",
    (False, True): "Call pending_events to inspect and address them.",
    (False, False): "Call pending_events for details.",
}
