"""Claude Code hooks: keep Claude's comments signed, and watch the PRs it opens.

Hooks run as short-lived processes on matching tool calls, so this module
uses the standard library only.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import shlex
import sys
from collections.abc import Iterator
from typing import Any

from .models import (
    AGENT_MARKER,
    DEFAULT_GITHUB_HOST,
    contains_agent_signature,
    has_agent_signature,
    validate_github_host,
)

__all__ = ["signature_hook", "subscribe_context", "subscribe_hook", "unsigned_comment"]

# --- PreToolUse: refuse unsigned GitHub comments -----------------------------
#
# ghark treats every unsigned comment by the reviewer's login as a review
# request. Claude posts with that login, so an unsigned comment from Claude
# wakes its own session. This hook denies Bash commands that would post one.
#
# The hook fails open. A body it cannot read with confidence -- a shell
# variable, a command substitution, stdin from a pipe, a missing file -- is
# allowed, because a false block stalls legitimate work while a rare miss costs
# one extra wake-up.

SIGNATURE_LINE = "🤖 Generated with [Claude Code](https://claude.com/claude-code)"


def signature_hook() -> None:
    """Run the PreToolUse hook: read the tool call on stdin, deny if unsigned.

    A denial is printed as ``hookSpecificOutput`` JSON with exit status 0;
    Claude Code shows ``permissionDecisionReason`` to Claude. Malformed input
    and every other tool are allowed silently.
    """
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        command = payload["tool_input"]["command"]
        raw_cwd = payload.get("cwd")
    except (ValueError, KeyError, TypeError):
        return
    if payload.get("tool_name") != "Bash" or not isinstance(command, str):
        return
    cwd = raw_cwd if isinstance(raw_cwd, str) and raw_cwd else os.getcwd()
    problem = unsigned_comment(command, cwd)
    if problem is None:
        return
    decision = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": _denial_reason(problem),
        }
    }
    print(json.dumps(decision))


def unsigned_comment(command: str, cwd: str) -> str | None:
    """Describe the first unsigned GitHub comment body ``command`` would post.

    :param command: The Bash command Claude is about to run.
    :param cwd: The directory relative file paths are resolved against.
    :returns: Where the unsigned body comes from, or ``None`` to allow.
    """
    if not _MAYBE_COMMENT.search(command):
        return None
    stripped, heredocs = _extract_heredocs(command)
    try:
        tokens = _shell_tokens(stripped)
    except ValueError:
        return None  # Unbalanced quotes; the body is not recoverable, so allow.
    for call in _gh_invocations(tokens, heredocs):
        for body in _call_bodies(call.args):
            if _is_unsigned(body, stripped, cwd, call.heredoc):
                return body.source
    return None


# --- PostToolUse: subscribe to the PRs Claude opens ---------------------------

SUBSCRIBE_TOOL = "mcp__ghark__subscribe"


def subscribe_hook() -> None:
    """Run the PostToolUse hook that reminds Claude to watch a new PR.

    Read the hook event from stdin. Print a ``hookSpecificOutput`` object when a
    Bash call created a pull request; print nothing otherwise. Malformed input
    is ignored so a hook failure never blocks the session.
    """
    try:
        event = json.load(sys.stdin)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return
    context = subscribe_context(event) if isinstance(event, dict) else None
    if context is None:
        return
    output = {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": context,
        }
    }
    json.dump(output, sys.stdout)


def subscribe_context(event: dict[str, Any], *, host: str | None = None) -> str | None:
    """Context for Claude after a successful ``gh pr create``, or ``None``."""
    if event.get("tool_name") != "Bash":
        return None
    tool_input = event.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str) or not _PR_CREATE.search(command):
        return None
    response = event.get("tool_response")
    if not isinstance(response, dict) or response.get("interrupted") is True:
        return None

    url = _created_pr_url(response, _resolve_host(host))
    if url is None:
        return (
            "A pull request was just created with `gh pr create`. Call the "
            f"`{SUBSCRIBE_TOOL}` tool with its URL so ghark watches it for "
            "review activity."
        )
    return (
        f"Pull request {url} was just created. Call the `{SUBSCRIBE_TOOL}` tool "
        f'with `pr` set to "{url}" so ghark watches it for review activity.'
    )


# --- Shell & gh invocation parsing --------------------------------------------


def _denial_reason(source: str) -> str:
    where = (
        "the end of that file"
        if source.startswith(("file ", "--input ", "field-file "))
        else "the end of the body"
    )
    return (
        f"This command posts a GitHub comment without an agent signature "
        f"(unsigned body from {source}). ghark treats unsigned comments from the "
        f"reviewer's account as new review requests, so this session would wake "
        f"on its own reply. Append this line (or {AGENT_MARKER}) to {where} "
        f"and run it again:\n\n"
        f"{SIGNATURE_LINE}"
    )


def _extract_heredocs(command: str) -> tuple[str, dict[str, _Heredoc]]:
    """Strip top-level heredoc bodies before shell lexing.

    Each top-level heredoc opener is replaced with ``<<__GHARK_HEREDOC_n__``
    and mapped to ``_Heredoc(quoted, body)``. Heredocs inside quoted strings
    (such as ``"$(cat <<'EOF' ...)"``) are left untouched.
    """
    lines = command.split("\n")
    out_lines: list[str] = []
    heredocs: dict[str, _Heredoc] = {}
    quote: str | None = None
    counter = 0
    idx = 0
    while idx < len(lines):
        rebuilt, quote, counter, pending = _scan_heredoc_line(
            lines[idx], quote, counter
        )
        idx += 1
        out_lines.append(rebuilt)
        for spec in pending:
            idx, heredocs[spec.key] = _consume_heredoc_body(lines, idx, spec)
    return "\n".join(out_lines), heredocs


def _scan_heredoc_line(
    line: str, quote: str | None, counter: int
) -> tuple[str, str | None, int, list[_HeredocSpec]]:
    pending: list[_HeredocSpec] = []
    rebuilt: list[str] = []
    j, n = 0, len(line)
    while j < n:
        ch = line[j]
        if quote is not None:
            step = 2 if quote == '"' and ch == "\\" else 1
            if step == 1 and ch == quote:
                quote = None
            rebuilt.append(line[j : j + step])
            j += step
            continue
        if ch == "\\":
            rebuilt.append(line[j : j + 2])
            j += 2
        elif ch in ("'", '"'):
            quote = ch
            rebuilt.append(ch)
            j += 1
        elif ch == "<" and line.startswith("<<", j):
            chunk, j, counter, spec = _match_heredoc_opener(line, j, counter)
            rebuilt.append(chunk)
            if spec is not None:
                pending.append(spec)
        else:
            rebuilt.append(ch)
            j += 1
    return "".join(rebuilt), quote, counter, pending


def _match_heredoc_opener(
    line: str, pos: int, counter: int
) -> tuple[str, int, int, _HeredocSpec | None]:
    if line.startswith("<<<", pos):
        return "<<<", pos + 3, counter, None
    match = _HEREDOC_OPENER.match(line, pos)
    if match is None:
        return "<<", pos + 2, counter, None
    key = f"__GHARK_HEREDOC_{counter}__"
    spec = _HeredocSpec(
        key=key,
        tag=match.group("qtag") or match.group("tag"),
        strip_tabs=bool(match.group("dash")),
        quoted=bool(match.group("q") or match.group("esc")),
    )
    return f"<<{key}", match.end(), counter + 1, spec


def _consume_heredoc_body(
    lines: list[str], idx: int, spec: _HeredocSpec
) -> tuple[int, _Heredoc]:
    body_lines: list[str] = []
    while idx < len(lines):
        body_line = lines[idx].removesuffix("\r")
        idx += 1
        candidate = body_line.lstrip("\t") if spec.strip_tabs else body_line
        if candidate == spec.tag:
            return idx, _Heredoc(quoted=spec.quoted, body="\n".join(body_lines))
        body_lines.append(candidate)
    return idx, _Heredoc(quoted=False, body="")


def _shell_tokens(command: str) -> list[str]:
    """Split ``command`` into words and one-token operators, newlines included."""
    lexer = shlex.shlex(
        command.replace("\\\r\n", " ").replace("\\\n", " "),
        posix=True,
        punctuation_chars="();<>|&\n",
    )
    lexer.whitespace_split = True
    lexer.whitespace = " \t\r"
    lexer.commenters = ""
    return list(lexer)


def _gh_invocations(tokens: list[str], heredocs: dict[str, _Heredoc]) -> list[_GhCall]:
    """Return each command-position ``gh`` call with its args and stdin heredoc."""
    calls: list[_GhCall] = []
    at_cmd = True
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if _is_cmd_separator(token):
            at_cmd = not token.endswith(")")
            i += 1
            continue
        if at_cmd and _ENV_ASSIGN.match(token):
            i += 1
            continue
        if at_cmd and (token == "gh" or token.endswith("/gh")):
            call, i, at_cmd = _collect_gh_call(tokens, i + 1, heredocs)
            calls.append(call)
            continue
        at_cmd = False
        i += 1
    return calls


def _collect_gh_call(
    tokens: list[str], i: int, heredocs: dict[str, _Heredoc]
) -> tuple[_GhCall, int, bool]:
    args: list[str] = []
    heredoc: _Heredoc | None = None
    while i < len(tokens):
        arg = tokens[i]
        if _is_cmd_separator(arg):
            return _GhCall(args, heredoc), i + 1, not arg.endswith(")")
        if arg == "<<" and i + 1 < len(tokens) and tokens[i + 1] in heredocs:
            heredoc = heredocs[tokens[i + 1]]
            i += 2
            continue
        if _is_operator(arg):
            i += 2 if i + 1 < len(tokens) and not _is_operator(tokens[i + 1]) else 1
            continue
        args.append(arg)
        i += 1
    return _GhCall(args, heredoc), i, False


def _call_bodies(args: list[str]) -> list[_Body]:
    match _strip_global_flags(args):
        case ["pr", "comment" | "review", *rest] | ["issue", "comment", *rest]:
            return _cli_bodies(rest)
        case ["api", *rest]:
            return _api_bodies(rest)
        case _:
            return []


def _strip_global_flags(args: list[str]) -> list[str]:
    """Skip leading global ``gh`` flags such as ``-R`` / ``--repo``."""
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in ("-R", "--repo"):
            i += 2
        elif arg.startswith("--repo=") or (arg.startswith("-R") and len(arg) > 2):
            i += 1
        else:
            break
    return args[i:]


def _cli_bodies(args: list[str]) -> list[_Body]:
    """Body sources of ``gh pr comment``, ``gh pr review`` or ``gh issue comment``."""
    bodies: list[_Body] = []
    i = 0
    while i < len(args):
        flag, inline, has_inline = _split_flag(args[i])
        if flag not in ("-b", "--body", "-F", "--body-file"):
            i += 1
            continue
        value, i = _flag_value(args, i, inline, has_inline)
        if value is not None:
            bodies.append(
                _LiteralBody("--body", value)
                if flag in ("-b", "--body")
                else _FileBody(f"file {value}", value)
            )
    return bodies


def _api_bodies(args: list[str]) -> list[_Body]:
    """Body sources of a ``gh api`` call that creates a comment or review."""
    req = _parse_api_args(args)
    if req.endpoint is None:
        return []
    method = req.method or ("POST" if req.fields or req.inputs else "GET")
    if method != "POST":
        return []
    path = req.endpoint.split("?", 1)[0].strip("/")
    if path == "graphql" or path.endswith("/graphql"):
        return _graphql_bodies(req.fields, req.inputs)
    if not _COMMENT_ENDPOINT.search(path):
        return []
    return _rest_comment_bodies(req.fields, req.inputs)


def _parse_api_args(args: list[str]) -> _ApiRequest:
    endpoint: str | None = None
    method: str | None = None
    fields: list[_ApiField] = []
    inputs: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        flag, inline, has_inline = _split_flag(arg)
        if flag not in _API_VALUE_FLAGS:
            if not arg.startswith("-") and endpoint is None:
                endpoint = arg
            i += 1
            continue
        raw_value, i = _flag_value(args, i, inline, has_inline)
        value = raw_value or ""
        if flag in ("-X", "--method"):
            method = value.upper()
        elif flag in ("-f", "--raw-field", "-F", "--field"):
            key, _, field_value = value.partition("=")
            fields.append(_ApiField(flag, key, field_value))
        elif flag == "--input":
            inputs.append(value)
    return _ApiRequest(endpoint, method, fields, inputs)


def _rest_comment_bodies(fields: list[_ApiField], inputs: list[str]) -> list[_Body]:
    bodies: list[_Body] = [
        _FileBody(f"--input {path}", path, is_json=True) for path in inputs
    ]
    for field in fields:
        if field.key != "body" and not field.key.endswith("[body]"):
            continue
        if field.flag in ("-F", "--field") and field.value.startswith("@"):
            bodies.append(_FileBody(f"field-file {field.key}", field.value[1:]))
        else:
            bodies.append(
                _LiteralBody(f"field {field.key}", field.value, key=field.key)
            )
    return bodies


def _graphql_bodies(fields: list[_ApiField], inputs: list[str]) -> list[_Body]:
    """Treat a comment mutation's fields as one body: signed if any field is."""
    has_file_field = any(
        f.flag in ("-F", "--field") and f.value.startswith("@") for f in fields
    )
    if inputs or has_file_field:
        return []  # Query or variables in a file; rare enough to allow.
    texts = [f.value for f in fields]
    if not any(_GRAPHQL_COMMENT.search(text) for text in texts):
        return []
    if not any("body" in text for text in texts):
        return []  # A bare approval carries no comment text.
    if any(f.key == "query" and contains_agent_signature(f.value) for f in fields):
        return []  # Inline signature literal inside GraphQL query; fail open.
    return [_GraphqlBody(tuple((f.key, f.value) for f in fields))]


def _is_unsigned(body: _Body, command: str, cwd: str, heredoc: _Heredoc | None) -> bool:
    """Whether ``body`` certainly lacks the signature once the shell runs."""
    match body:
        case _FileBody(path=path, is_json=is_json):
            return _is_unsigned_file(path, is_json, command, cwd, heredoc)
        case _GraphqlBody(fields=fields):
            resolved = [_literal_text(val, command, key=key) for key, val in fields]
            if any(text is None for text in resolved):
                return False
            return not any(has_agent_signature(t) for t in resolved if t is not None)
        case _LiteralBody(value=value, key=key):
            text = _literal_text(value, command, key=key)
            return text is not None and not has_agent_signature(text)


def _is_unsigned_file(
    path: str, is_json: bool, command: str, cwd: str, heredoc: _Heredoc | None
) -> bool:
    text = _read_body_source(path, command, cwd, heredoc)
    if text is None:
        return False
    if not is_json:
        return not has_agent_signature(text)
    try:
        bodies = list(_json_bodies(json.loads(text)))
    except ValueError:
        return False
    return any(not has_agent_signature(body) for body in bodies)


def _read_body_source(
    path: str, command: str, cwd: str, heredoc: _Heredoc | None
) -> str | None:
    if path == "-":
        return heredoc.body if heredoc is not None and heredoc.quoted else None
    if command.count(path) > 1:
        return None  # The command itself writes or copies this file first.
    try:
        with open(os.path.join(cwd, os.path.expanduser(path)), encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return None


def _json_bodies(value: Any) -> Iterator[str]:
    """Yield every string under a ``body`` key in a JSON request payload."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "body" and isinstance(item, str):
                yield item
            else:
                yield from _json_bodies(item)
    elif isinstance(value, list):
        for item in value:
            yield from _json_bodies(item)


def _literal_text(value: str, command: str, *, key: str = "") -> str | None:
    """Return the text the shell passes for ``value``, or ``None`` if unknown."""
    if f"'{value}'" in command or (bool(key) and f"'{key}={value}'" in command):
        return value
    heredoc = _HEREDOC.fullmatch(value.strip())
    if heredoc is not None:
        if heredoc["q"]:
            return heredoc["text"]
        value = heredoc["text"]
    return None if _EXPANSION.search(value) else value


def _flag_value(
    args: list[str], index: int, inline: str, has_inline: bool
) -> tuple[str | None, int]:
    if has_inline:
        return inline, index + 1
    return (args[index + 1] if index + 1 < len(args) else None), index + 2


def _split_flag(arg: str) -> tuple[str, str, bool]:
    if arg.startswith("--"):
        flag, eq, inline = arg.partition("=")
        return flag, inline, bool(eq)
    if arg.startswith("-") and len(arg) > 2:
        return arg[:2], arg[2:], True
    return arg, "", False


def _is_cmd_separator(token: str) -> bool:
    return bool(token) and set(token) <= _CMD_SEPARATORS


def _is_operator(token: str) -> bool:
    return bool(token) and set(token) <= _SEPARATORS


def _resolve_host(host: str | None) -> str:
    raw = (
        host
        if host is not None
        else (
            os.environ.get("GHARK_HOST", "").strip()
            or os.environ.get("GH_HOST", "").strip()
        )
    )
    if not raw:
        return DEFAULT_GITHUB_HOST
    try:
        return validate_github_host(raw)
    except ValueError:
        return DEFAULT_GITHUB_HOST


def _created_pr_url(response: dict[str, Any], host: str) -> str | None:
    """The last PR URL ``gh pr create`` printed on stdout, if any."""
    stdout = response.get("stdout")
    if not isinstance(stdout, str):
        return None
    pattern = re.compile(
        rf"(?<![A-Za-z0-9+.:/-])https?://(?i:{re.escape(host)})"
        r"/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]*(?![A-Za-z0-9])"
    )
    urls = pattern.findall(stdout)
    return urls[-1] if urls else None


# --- Internal records & patterns ----------------------------------------------


@dataclasses.dataclass(frozen=True, slots=True)
class _Heredoc:
    quoted: bool
    body: str


@dataclasses.dataclass(frozen=True, slots=True)
class _HeredocSpec:
    key: str
    tag: str
    strip_tabs: bool
    quoted: bool


@dataclasses.dataclass(frozen=True, slots=True)
class _GhCall:
    args: list[str]
    heredoc: _Heredoc | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class _ApiField:
    flag: str
    key: str
    value: str


@dataclasses.dataclass(frozen=True, slots=True)
class _ApiRequest:
    endpoint: str | None
    method: str | None
    fields: list[_ApiField]
    inputs: list[str]


@dataclasses.dataclass(frozen=True, slots=True)
class _LiteralBody:
    source: str
    value: str
    key: str = ""


@dataclasses.dataclass(frozen=True, slots=True)
class _FileBody:
    source: str
    path: str
    is_json: bool = False


@dataclasses.dataclass(frozen=True, slots=True)
class _GraphqlBody:
    fields: tuple[tuple[str, str], ...]
    source: str = "graphql"


_Body = _LiteralBody | _FileBody | _GraphqlBody

_MAYBE_COMMENT = re.compile(r"\bgh\b.*\b(?:comment|review|api)\b", re.DOTALL)
_SEPARATORS = frozenset("();<>|&\n")
_CMD_SEPARATORS = frozenset("();|&\n")
_ENV_ASSIGN = re.compile(r"^[A-Za-z_]\w*=")
_EXPANSION = re.compile(r"\$[({\w@*#?!-]|`")
_HEREDOC = re.compile(
    r"\$\(\s*cat\s*<<-?\s*(?P<q>['\"]?)(?P<tag>\w+)(?P=q)[ \t]*\n"
    r"(?P<text>.*)\n[ \t]*(?P=tag)\s*\)",
    re.DOTALL,
)
_HEREDOC_OPENER = re.compile(
    r"<<(?P<dash>-?)[ \t]*"
    r"(?:(?P<q>['\"])(?P<qtag>[A-Za-z_]\w*)(?P=q)|(?P<esc>\\)?(?P<tag>[A-Za-z_]\w*))"
    r"(?=$|[ \t\r;|&)><])"
)
_COMMENT_ENDPOINT = re.compile(r"/(?:comments|reviews|replies)$|/reviews/\d+/events$")
_GRAPHQL_COMMENT = re.compile(
    r"\b(?:addComment|addPullRequestReview|addPullRequestReviewComment"
    r"|addPullRequestReviewThreadReply|submitPullRequestReview)\b"
)
_API_VALUE_FLAGS = frozenset(
    {"-X", "--method", "-f", "--raw-field", "-F", "--field", "-H", "--header"}
    | {"--input", "-q", "--jq", "-t", "--template", "--hostname", "--cache"}
    | {"-p", "--preview"}
)
_PR_CREATE = re.compile(
    r"\bgh\s+(?:(?:-R(?:\s+|=)?|--repo[\s=])\S+\s+)?pr\s+(?:create|new)\b"
)
