"""Claude Code hooks: keep Claude's comments signed, and watch the PRs it opens.

Hooks run as short-lived processes on matching tool calls, so this module
uses the standard library only.
"""

import dataclasses
import json
import os
import re
import shlex
import sys
from collections.abc import Iterator
from typing import Any

from .models import contains_agent_signature, has_agent_signature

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
        # Unbalanced quotes; the body is not recoverable, so allow.
        return None
    for call in _gh_invocations(tokens, heredocs):
        match _strip_global_flags(call.args):
            case ["pr", "comment" | "review", *rest] | ["issue", "comment", *rest]:
                bodies = _cli_bodies(rest)
            case ["api", *rest]:
                bodies = _api_bodies(rest)
            case _:
                continue
        for body in bodies:
            if _is_unsigned(body, stripped, cwd, call.heredoc):
                return body.source
    return None


@dataclasses.dataclass(frozen=True, slots=True)
class _GhCall:
    args: list[str]
    heredoc: tuple[bool, str] | None = None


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
# gh api flags that consume the next argument, so it is not the endpoint.
_API_VALUE_FLAGS = frozenset(
    {"-X", "--method", "-f", "--raw-field", "-F", "--field", "-H", "--header"}
    | {"--input", "-q", "--jq", "-t", "--template", "--hostname", "--cache"}
    | {"-p", "--preview"}
)


def _denial_reason(source: str) -> str:
    where = (
        "the end of that file"
        if source.startswith(("file ", "--input ", "field-file "))
        else "the end of the body"
    )
    return (
        f"This command posts a GitHub comment without the Claude Code signature "
        f"(unsigned body from {source}). ghark treats unsigned comments from the "
        f"reviewer's account as new review requests, so this session would wake "
        f"on its own reply. Append this line to {where} and run it again:\n\n"
        f"{SIGNATURE_LINE}"
    )


def _match_heredoc_opener(
    line: str, pos: int, counter: int
) -> tuple[str, int, int, tuple[str, str, bool, bool] | None]:
    if line.startswith("<<<", pos):
        return "<<<", pos + 3, counter, None
    if match := _HEREDOC_OPENER.match(line, pos):
        key = f"__GHARK_HEREDOC_{counter}__"
        tag = match.group("qtag") or match.group("tag")
        quoted = bool(match.group("q") or match.group("esc"))
        strip_tabs = bool(match.group("dash"))
        return f"<<{key}", match.end(), counter + 1, (key, tag, strip_tabs, quoted)
    return "<<", pos + 2, counter, None


def _scan_heredoc_line(
    line: str, quote: str | None, counter: int
) -> tuple[str, str | None, int, list[tuple[str, str, bool, bool]]]:
    pending: list[tuple[str, str, bool, bool]] = []
    rebuilt: list[str] = []
    j = 0
    n = len(line)
    while j < n:
        ch = line[j]
        if quote is not None:
            if quote == '"' and ch == "\\":
                end = min(j + 2, n)
                rebuilt.append(line[j:end])
                j = end
                continue
            if ch == quote:
                quote = None
            rebuilt.append(ch)
            j += 1
            continue
        if ch == "\\":
            end = min(j + 2, n)
            rebuilt.append(line[j:end])
            j = end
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


def _consume_heredoc_body(
    lines: list[str], idx: int, tag: str, strip_tabs: bool, quoted: bool
) -> tuple[int, tuple[bool, str]]:
    body_lines: list[str] = []
    while idx < len(lines):
        body_line = lines[idx].removesuffix("\r")
        idx += 1
        candidate = body_line.lstrip("\t") if strip_tabs else body_line
        if candidate == tag:
            return idx, (quoted, "\n".join(body_lines))
        body_lines.append(candidate)
    return idx, (False, "")


def _extract_heredocs(command: str) -> tuple[str, dict[str, tuple[bool, str]]]:
    """Strip top-level heredoc bodies before shell lexing.

    Each top-level heredoc opener is replaced with ``<<__GHARK_HEREDOC_n__``
    and mapped to ``(quoted, body_text)``. Heredocs inside quoted strings
    (such as ``"$(cat <<'EOF' ...)"``) are left untouched.
    """
    lines = command.split("\n")
    out_lines: list[str] = []
    heredocs: dict[str, tuple[bool, str]] = {}
    quote: str | None = None
    counter = 0
    idx = 0

    while idx < len(lines):
        line = lines[idx]
        idx += 1
        rebuilt, quote, counter, pending = _scan_heredoc_line(line, quote, counter)
        out_lines.append(rebuilt)
        for key, tag, strip_tabs, quoted in pending:
            idx, heredocs[key] = _consume_heredoc_body(
                lines, idx, tag, strip_tabs, quoted
            )

    return "\n".join(out_lines), heredocs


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


def _is_cmd_separator(token: str) -> bool:
    return bool(token) and set(token) <= _CMD_SEPARATORS


def _is_operator(token: str) -> bool:
    return bool(token) and set(token) <= _SEPARATORS


def _gh_invocations(
    tokens: list[str], heredocs: dict[str, tuple[bool, str]]
) -> list[_GhCall]:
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
            args: list[str] = []
            heredoc: tuple[bool, str] | None = None
            i += 1
            while i < len(tokens):
                arg = tokens[i]
                if _is_cmd_separator(arg):
                    at_cmd = not arg.endswith(")")
                    i += 1
                    break
                if arg == "<<" and i + 1 < len(tokens) and tokens[i + 1] in heredocs:
                    heredoc = heredocs[tokens[i + 1]]
                    i += 2
                    continue
                if _is_operator(arg):
                    i += 1
                    if i < len(tokens) and not _is_operator(tokens[i]):
                        i += 1
                    continue
                args.append(arg)
                i += 1
            else:
                at_cmd = False
            calls.append(_GhCall(args, heredoc))
            continue
        at_cmd = False
        i += 1
    return calls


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
        arg = args[i]
        value = args[i + 1] if i + 1 < len(args) else None
        if arg in ("-b", "--body") and value is not None:
            bodies.append(_LiteralBody("--body", value))
            i += 1
        elif arg in ("-F", "--body-file") and value is not None:
            bodies.append(_FileBody(f"file {value}", value))
            i += 1
        elif arg.startswith("--body="):
            bodies.append(_LiteralBody("--body", arg.removeprefix("--body=")))
        elif arg.startswith("--body-file="):
            path = arg.removeprefix("--body-file=")
            bodies.append(_FileBody(f"file {path}", path))
        elif arg.startswith("-b") and len(arg) > 2:
            bodies.append(_LiteralBody("--body", arg[2:]))
        elif arg.startswith("-F") and len(arg) > 2:
            path = arg[2:]
            bodies.append(_FileBody(f"file {path}", path))
        i += 1
    return bodies


def _split_api_flag(arg: str) -> tuple[str, str, bool]:
    if arg.startswith("--"):
        flag, eq, inline = arg.partition("=")
        return flag, inline, bool(eq)
    if arg.startswith("-") and len(arg) > 2:
        return arg[:2], arg[2:], True
    return arg, "", False


def _parse_api_args(
    args: list[str],
) -> tuple[str | None, str | None, list[tuple[str, str, str]], list[str]]:
    endpoint: str | None = None
    method: str | None = None
    fields: list[tuple[str, str, str]] = []  # (flag, key, value)
    inputs: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        flag, inline, has_eq = _split_api_flag(arg)
        if flag not in _API_VALUE_FLAGS:
            if not arg.startswith("-") and endpoint is None:
                endpoint = arg
            i += 1
            continue
        if has_eq:
            value = inline
        else:
            i += 1
            value = args[i] if i < len(args) else ""
        if flag in ("-X", "--method"):
            method = value.upper()
        elif flag in ("-f", "--raw-field", "-F", "--field"):
            key, _, field_value = value.partition("=")
            fields.append((flag, key, field_value))
        elif flag == "--input":
            inputs.append(value)
        i += 1
    return endpoint, method, fields, inputs


def _rest_comment_bodies(
    fields: list[tuple[str, str, str]], inputs: list[str]
) -> list[_Body]:
    bodies: list[_Body] = [
        _FileBody(f"--input {path}", path, is_json=True) for path in inputs
    ]
    for flag, key, value in fields:
        if key != "body" and not key.endswith("[body]"):
            continue
        if flag in ("-F", "--field") and value.startswith("@"):
            bodies.append(_FileBody(f"field-file {key}", value[1:]))
        else:
            bodies.append(_LiteralBody(f"field {key}", value, key=key))
    return bodies


def _api_bodies(args: list[str]) -> list[_Body]:
    """Body sources of a ``gh api`` call that creates a comment or review."""
    endpoint, method, fields, inputs = _parse_api_args(args)
    if endpoint is None:
        return []
    if method is None:
        method = "POST" if fields or inputs else "GET"
    if method != "POST":
        return []
    path = endpoint.split("?", 1)[0].strip("/")
    if path == "graphql" or path.endswith("/graphql"):
        return _graphql_bodies(fields, inputs)
    if not _COMMENT_ENDPOINT.search(path):
        return []
    return _rest_comment_bodies(fields, inputs)


def _graphql_bodies(
    fields: list[tuple[str, str, str]], inputs: list[str]
) -> list[_Body]:
    """Treat a comment mutation's fields as one body: signed if any field is."""
    if inputs or any(
        flag in ("-F", "--field") and value.startswith("@") for flag, _, value in fields
    ):
        return []  # Query or variables in a file; rare enough to allow.
    texts = [value for _, _, value in fields]
    if not any(_GRAPHQL_COMMENT.search(text) for text in texts):
        return []
    if not any("body" in text for text in texts):
        return []  # A bare approval carries no comment text.
    if any(
        key == "query" and contains_agent_signature(value) for _, key, value in fields
    ):
        return []  # Inline signature literal inside GraphQL query; fail open.
    return [_GraphqlBody(tuple((key, value) for _, key, value in fields))]


def _is_unsigned(
    body: _Body,
    command: str,
    cwd: str,
    heredoc: tuple[bool, str] | None,
) -> bool:
    """Whether ``body`` certainly lacks the signature once the shell runs."""
    match body:
        case _FileBody(path=path, is_json=is_json):
            return _is_unsigned_file(path, is_json, command, cwd, heredoc)
        case _GraphqlBody(fields=fields):
            resolved = [_literal_text(value, command, key=key) for key, value in fields]
            if any(text is None for text in resolved):
                return False
            return not any(
                has_agent_signature(text) for text in resolved if text is not None
            )
        case _LiteralBody(value=value, key=key):
            text = _literal_text(value, command, key=key)
            return text is not None and not has_agent_signature(text)


def _is_unsigned_file(
    path: str,
    is_json: bool,
    command: str,
    cwd: str,
    heredoc: tuple[bool, str] | None,
) -> bool:
    if path == "-":
        # Stdin: only a complete quoted heredoc attached to this gh call is readable.
        if heredoc is None or not heredoc[0]:
            return False
        text = heredoc[1]
    else:
        if command.count(path) > 1:
            return False  # The command itself writes or copies this file first.
        try:
            with open(
                os.path.join(cwd, os.path.expanduser(path)), encoding="utf-8"
            ) as f:
                text = f.read()
        except (OSError, UnicodeDecodeError):
            return False
    if is_json:
        try:
            bodies = list(_json_bodies(json.loads(text)))
        except ValueError:
            return False
        return any(not has_agent_signature(body) for body in bodies)
    return not has_agent_signature(text)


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
    """Return the text the shell passes for ``value``, or ``None`` if unknown.

    The lexer drops quoting, so a ``$`` or backtick may be literal (single
    quotes, quoted heredoc) or an expansion. Text that appears single-quoted in
    the command is literal; a ``$(cat <<'EOF' ...)`` body is literal; anything
    else with an expansion may receive the signature at run time.
    """
    if f"'{value}'" in command or (bool(key) and f"'{key}={value}'" in command):
        return value
    heredoc = _HEREDOC.fullmatch(value.strip())
    if heredoc is not None:
        if heredoc["q"]:
            return heredoc["text"]
        value = heredoc["text"]
    return None if _EXPANSION.search(value) else value


# --- PostToolUse: subscribe to the PRs Claude opens ---------------------------

SUBSCRIBE_TOOL = "mcp__ghark__subscribe"

_PR_CREATE = re.compile(
    r"\bgh\s+(?:(?:-R(?:\s+|=)?|--repo[\s=])\S+\s+)?pr\s+(?:create|new)\b"
)
_PR_URL = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")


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


def subscribe_context(event: dict[str, Any]) -> str | None:
    """Context for Claude after a successful ``gh pr create``, or ``None``.

    :param event: The PostToolUse hook input.
    """
    if event.get("tool_name") != "Bash":
        return None
    tool_input = event.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str) or not _PR_CREATE.search(command):
        return None
    response = event.get("tool_response")
    if not isinstance(response, dict) or _failed(response):
        return None

    url = _created_pr_url(response)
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


def _failed(response: dict[str, Any]) -> bool:
    """Whether a Bash tool response reports an unsuccessful run.

    Claude Code sends a non-zero exit to ``PostToolUseFailure`` instead, and
    the Bash response carries no exit code. An interrupted run is the one
    failure left to detect here.
    """
    return response.get("interrupted") is True


def _created_pr_url(response: dict[str, Any]) -> str | None:
    """The last PR URL ``gh pr create`` printed on stdout, if any."""
    stdout = response.get("stdout")
    if not isinstance(stdout, str):
        return None
    urls = _PR_URL.findall(stdout)
    return urls[-1] if urls else None
