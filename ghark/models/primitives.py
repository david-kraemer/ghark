"""Pure Layer-0 enums, constants, parsers, and stdlib utilities."""

import contextlib
import datetime
import enum
import re
import socket
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal

__all__ = [
    "AGENT_MARKER",
    "CLAUDE_SIGNATURE",
    "DEFAULT_GITHUB_HOST",
    "DEFAULT_WAKE_TRIGGERS",
    "MAX_BODY_CHARS",
    "ActivityKind",
    "CheckState",
    "MergeState",
    "Mergeability",
    "PullRequestStatus",
    "ReviewState",
    "WakeTrigger",
    "bound_body",
    "bound_diff_hunk",
    "coerce_enum",
    "contains_agent_signature",
    "format_utc_iso",
    "has_agent_signature",
    "is_valid_session_id",
    "normalize_reviewers",
    "parse_utc_iso",
    "parse_wake_triggers",
    "resolve_github_host",
    "validate_github_host",
    "validate_session_id",
]


# --- Constants & enums --------------------------------------------------------

DEFAULT_GITHUB_HOST = "github.com"
AGENT_MARKER = "<!-- ghark:agent -->"
CLAUDE_SIGNATURE = "Generated with [Claude Code]"
MAX_BODY_CHARS = 8_000


class WakeTrigger(enum.StrEnum):
    REVIEW = "review"
    MERGED = "merged"
    CLOSED = "closed"
    CI_FAILURE = "ci_failure"
    CONFLICT = "conflict"
    APPROVED = "approved"
    CI_SUCCESS = "ci_success"
    BEHIND = "behind"
    REOPENED = "reopened"
    REVIEW_REQUESTED = "review_requested"
    READY_FOR_REVIEW = "ready_for_review"
    LABELED = "labeled"
    COMMENT_EDITED = "comment_edited"


DEFAULT_WAKE_TRIGGERS: frozenset[WakeTrigger] = frozenset(
    {
        WakeTrigger.REVIEW,
        WakeTrigger.MERGED,
        WakeTrigger.CLOSED,
        WakeTrigger.CI_FAILURE,
        WakeTrigger.CONFLICT,
    }
)


class ActivityKind(enum.StrEnum):
    COMMIT = "commit"
    REVIEW = "review"
    COMMENT = "comment"
    THREAD_COMMENT = "thread_comment"
    COMMENT_EDITED = "comment_edited"
    CHECKS = "checks"
    MERGEABILITY = "mergeability"
    CLOSED = "closed"
    MERGED = "merged"
    REOPENED = "reopened"
    REVIEW_REQUESTED = "review_requested"
    READY_FOR_REVIEW = "ready_for_review"
    LABELED = "labeled"


class ReviewState(enum.StrEnum):
    APPROVED = "APPROVED"
    CHANGES_REQUESTED = "CHANGES_REQUESTED"
    COMMENTED = "COMMENTED"
    DISMISSED = "DISMISSED"
    PENDING = "PENDING"
    REVIEWED = "REVIEWED"
    UNKNOWN = "UNKNOWN"


class PullRequestStatus(enum.StrEnum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    MERGED = "MERGED"
    UNKNOWN = "UNKNOWN"


class Mergeability(enum.StrEnum):
    MERGEABLE = "MERGEABLE"
    CONFLICTING = "CONFLICTING"
    UNKNOWN = "UNKNOWN"


class MergeState(enum.StrEnum):
    BEHIND = "BEHIND"
    BLOCKED = "BLOCKED"
    CLEAN = "CLEAN"
    DIRTY = "DIRTY"
    DRAFT = "DRAFT"
    HAS_HOOKS = "HAS_HOOKS"
    UNKNOWN = "UNKNOWN"
    UNSTABLE = "UNSTABLE"


class CheckState(enum.StrEnum):
    ERROR = "ERROR"
    EXPECTED = "EXPECTED"
    FAILURE = "FAILURE"
    PENDING = "PENDING"
    SUCCESS = "SUCCESS"
    UNKNOWN = "UNKNOWN"


# --- Shared pure utilities ----------------------------------------------------


def parse_utc_iso(value: Any) -> datetime.datetime:
    """Parse a timezone-aware ISO 8601 timestamp string into UTC."""
    if not isinstance(value, str) or not value:
        raise ValueError("Timestamp must be an ISO 8601 string.")
    parsed = datetime.datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("Timestamp must include a timezone.")
    try:
        return parsed.astimezone(datetime.UTC)
    except OverflowError as exc:
        raise ValueError("Timestamp is out of UTC range.") from exc


def format_utc_iso(
    value: datetime.datetime,
    *,
    timespec: Literal[
        "auto", "hours", "minutes", "seconds", "milliseconds", "microseconds"
    ] = "auto",
) -> str:
    """Format a timezone-aware datetime as a UTC ISO 8601 string with ``Z``."""
    if value.utcoffset() is None:
        raise ValueError("Timestamp must include a timezone.")
    try:
        utc_value = value.astimezone(datetime.UTC)
    except OverflowError as exc:
        raise ValueError("Timestamp is out of UTC range.") from exc
    return utc_value.isoformat(timespec=timespec).replace("+00:00", "Z")


def coerce_enum[E: enum.StrEnum](
    enum_type: type[E],
    value: Any,
    default: E,
    *,
    blank: E | None = None,
) -> E:
    """Coerce ``value`` to ``enum_type``, falling back to ``default`` (or ``blank``)."""
    if isinstance(value, enum_type):
        return value
    if isinstance(value, str):
        text = value.strip() if blank is not None else value
        if blank is not None and not text:
            return blank
        with contextlib.suppress(ValueError):
            return enum_type(text)
        return default
    return default if blank is None else blank


def normalize_reviewers(values: Iterable[str]) -> frozenset[str]:
    """Normalize reviewer logins to non-empty lowercase names."""
    return frozenset(
        stripped.lower() for value in values if (stripped := value.strip())
    )


def parse_wake_triggers(
    raw: str | Sequence[str],
    *,
    base: frozenset[WakeTrigger] = DEFAULT_WAKE_TRIGGERS,
    allow_empty: bool = True,
) -> frozenset[WakeTrigger]:
    """Parse explicit wake triggers or ``+``/``-`` deltas against ``base``."""
    tokens = _tokenize_wake_triggers(raw)
    if not tokens:
        if not allow_empty:
            raise ValueError(
                "wake_on cannot be empty; pass 'none' to disable wake triggers "
                "or omit wake_on to inherit the session default."
            )
        return base
    deltas = [tok[0] in {"+", "-"} for tok in tokens]
    if any(deltas):
        if not all(deltas):
            raise ValueError(
                "Cannot mix explicit wake triggers with '+'/'-' modifiers."
            )
        return _apply_wake_deltas(tokens, base)
    if "none" in tokens:
        if set(tokens) != {"none"}:
            raise ValueError("'none' cannot be combined with other wake triggers.")
        return frozenset()
    return frozenset(_parse_wake_trigger(tok) for tok in tokens)


def bound_body(text: str, *, max_chars: int = MAX_BODY_CHARS) -> str:
    """Bound an event body while preserving formatting within the limit."""
    if max_chars < 1:
        raise ValueError("Body limit must be positive.")
    if len(text) <= max_chars:
        return text
    if max_chars > len(_BODY_TRUNCATED):
        return text[: max_chars - len(_BODY_TRUNCATED)] + _BODY_TRUNCATED
    return "…" if max_chars == 1 else text[: max_chars - 1] + "…"


def bound_diff_hunk(hunk: str, *, max_lines: int = 20, max_chars: int = 2_000) -> str:
    """Bound a diff hunk by keeping its trailing context near the commented line."""
    if max_lines < 1 or max_chars < 1:
        raise ValueError("Diff hunk bounds must be positive.")
    lines = hunk.splitlines()
    truncated = len(lines) > max_lines
    tail_text = "\n".join(lines[-max_lines:]) if truncated else hunk
    bounded = f"…\n{tail_text}" if truncated else tail_text
    if len(bounded) <= max_chars:
        return bounded
    if truncated and max_chars > 2:
        return "…\n" + tail_text[-(max_chars - 2) :]
    tail = tail_text[-(max_chars - 1) :] if max_chars > 1 else ""
    return "…" + tail


def contains_agent_signature(text: str) -> bool:
    """Whether an agent signature marker appears anywhere in ``text``."""
    lowered = text.lower()
    return any(marker in lowered for marker in _AGENT_SIGNATURES)


def has_agent_signature(text: str) -> bool:
    """Whether an agent signature terminates the last non-empty, non-quoted line."""
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped or stripped.startswith(">"):
            continue
        return stripped.lower().endswith(_AGENT_MARKER_LOWER) or bool(
            _CLAUDE_SIGNATURE_LINE.fullmatch(stripped)
        )
    return False


def validate_github_host(host: str) -> str:
    """Normalize and validate a GitHub hostname (e.g. ``github.com``)."""
    if not isinstance(host, str):
        raise ValueError("GitHub host must be a hostname string.")
    normalized = host.strip().lower()
    tld = normalized.rsplit(".", 1)[-1]
    valid_syntax = len(normalized) <= 253 and bool(_GITHUB_HOST.fullmatch(normalized))
    valid_tld = any("a" <= ch <= "z" for ch in tld) and tld not in _LOCAL_TLDS
    if not valid_syntax or not valid_tld or _is_ipv4_literal(normalized):
        raise ValueError(
            f"Invalid GitHub host {host!r}; expected a bare DNS hostname "
            f"such as {DEFAULT_GITHUB_HOST!r}."
        )
    return normalized


def resolve_github_host(env: Mapping[str, str]) -> str:
    """Resolve GitHub host from ``GHARK_HOST``, else ``GH_HOST``, else default."""
    raw = env.get("GHARK_HOST", "").strip() or env.get("GH_HOST", "").strip()
    return validate_github_host(raw) if raw else DEFAULT_GITHUB_HOST


def is_valid_session_id(session: str) -> bool:
    """Whether ``session`` is a safe ASCII session identifier for state filenames."""
    return isinstance(session, str) and bool(_SESSION_ID.fullmatch(session))


def validate_session_id(session: str) -> str:
    """Return ``session`` if valid for state filenames, else raise ``ValueError``."""
    if not is_valid_session_id(session):
        raise ValueError(f"Invalid session ID: {session!r}")
    return session


# --- Internal helpers & patterns ----------------------------------------------


def _tokenize_wake_triggers(raw: str | Sequence[str]) -> list[str]:
    parts = raw.split(",") if isinstance(raw, str) else raw
    tokens: list[str] = []
    for item in parts:
        if not isinstance(item, str):
            raise ValueError("Wake trigger entries must be strings.")
        if stripped := item.strip().lower():
            tokens.append(stripped)
    return tokens


def _apply_wake_deltas(
    tokens: Sequence[str], base: frozenset[WakeTrigger]
) -> frozenset[WakeTrigger]:
    selected = set(base)
    for tok in tokens:
        trigger = _parse_wake_trigger(tok[1:].strip())
        if tok[0] == "+":
            selected.add(trigger)
        else:
            selected.discard(trigger)
    return frozenset(selected)


def _parse_wake_trigger(name: str) -> WakeTrigger:
    try:
        return WakeTrigger(name)
    except ValueError as exc:
        valid = ", ".join(t.value for t in WakeTrigger)
        raise ValueError(
            f"Unknown wake trigger {name!r}; expected one of: {valid}, or 'none'."
        ) from exc


def _is_ipv4_literal(host: str) -> bool:
    try:
        socket.inet_aton(host)
    except OSError:
        return False
    return True


_AGENT_MARKER_LOWER = AGENT_MARKER.lower()
_AGENT_SIGNATURES = (CLAUDE_SIGNATURE.lower(), _AGENT_MARKER_LOWER)
_CLAUDE_SIGNATURE_LINE = re.compile(
    r"^(?:🤖\s*)?generated with \[claude code\](?:\(https?://[^\s)]+\))?$",
    re.IGNORECASE,
)
_BODY_TRUNCATED = "\n… [truncated]"
_LOCAL_TLDS = frozenset({"local", "localhost"})
_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_GITHUB_HOST = re.compile(rf"^{_DNS_LABEL}(?:\.{_DNS_LABEL})+$", re.ASCII)
_SESSION_ID = re.compile(r"[\w-]{1,128}", re.ASCII)
