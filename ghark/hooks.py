"""Claude Code hooks: keep Claude's comments signed, and watch the PRs it opens.

Hooks run as short-lived processes on matching tool calls, so this module
uses the standard library only.
"""

import dataclasses
import json
import os
import pathlib
import re
import sys
from collections.abc import Iterator
from typing import Any

from .models import (
    AGENT_MARKER,
    DEFAULT_GITHUB_HOST,
    contains_agent_signature,
    has_agent_signature,
    resolve_github_host,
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
    except ValueError, KeyError, TypeError:
        return
    if payload.get("tool_name") != "Bash" or not isinstance(command, str):
        return
    cwd = raw_cwd if isinstance(raw_cwd, str) and raw_cwd else str(pathlib.Path.cwd())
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
    try:
        stripped, heredocs = _extract_heredocs(command)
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
    except json.JSONDecodeError, UnicodeDecodeError:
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
    if not isinstance(command, str) or not _is_pr_create_command(command):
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


def _is_pr_create_command(command: str) -> bool:
    if not _MAYBE_PR_CREATE.search(command):
        return False
    try:
        stripped, heredocs = _extract_heredocs(command)
        tokens = _shell_tokens(stripped)
    except ValueError:
        return False
    for call in _gh_invocations(tokens, heredocs):
        args = _strip_global_flags(call.args)
        if [tok.value for tok in args[:2]] in (["pr", "create"], ["pr", "new"]):
            return True
    return False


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
    or ``$(...)`` substitutions (such as ``"$(cat <<'EOF' ...)"``) are left
    untouched.
    """
    out: list[str] = []
    heredocs: dict[str, _Heredoc] = {}
    pending: list[_HeredocSpec] = []
    quote: str | None = None
    counter = 0
    pos, n = 0, len(command)
    while pos < n:
        if command[pos] == "\n":
            out.append("\n")
            pos += 1
            for spec in pending:
                pos, heredocs[spec.key] = _consume_heredoc_body(command, pos, spec)
            pending.clear()
            continue
        if quote is not None:
            chunk, pos, quote = _advance_heredoc_quoted(command, pos, quote)
            out.append(chunk)
            continue
        chunk, pos, quote, counter, spec = _advance_heredoc_unquoted(
            command, pos, counter
        )
        out.append(chunk)
        if spec is not None:
            pending.append(spec)
    return "".join(out), heredocs


def _advance_heredoc_quoted(
    command: str, pos: int, quote: str
) -> tuple[str, int, str | None]:
    ch = command[pos]
    if quote == '"' and command.startswith("$(", pos):
        end = _consume_cmd_subst(command, pos)
        return command[pos:end], end, quote
    step = 2 if quote == '"' and ch == "\\" else 1
    next_quote = None if step == 1 and ch == quote else quote
    return command[pos : pos + step], pos + step, next_quote


def _advance_heredoc_unquoted(
    command: str, pos: int, counter: int
) -> tuple[str, int, str | None, int, _HeredocSpec | None]:
    ch = command[pos]
    if ch == "\\":
        return command[pos : pos + 2], pos + 2, None, counter, None
    if ch == "#" and (pos == 0 or command[pos - 1] in _WORD_BREAKS):
        nl = command.find("\n", pos + 1)
        end = len(command) if nl == -1 else nl
        return command[pos:end], end, None, counter, None
    if (end := _consume_dollar_span(command, pos)) is not None:
        return command[pos:end], end, None, counter, None
    if ch in ("'", '"'):
        return ch, pos + 1, ch, counter, None
    if command.startswith("<<", pos):
        chunk, end, counter, spec = _match_heredoc_opener(command, pos, counter)
        return chunk, end, None, counter, spec
    return ch, pos + 1, None, counter, None


def _match_heredoc_opener(
    command: str, pos: int, counter: int
) -> tuple[str, int, int, _HeredocSpec | None]:
    if command.startswith("<<<", pos):
        return "<<<", pos + 3, counter, None
    match = _HEREDOC_OPENER.match(command, pos)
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
    command: str, pos: int, spec: _HeredocSpec
) -> tuple[int, _Heredoc]:
    body_lines: list[str] = []
    n = len(command)
    while pos < n:
        nl = command.find("\n", pos)
        end = n if nl == -1 else nl
        body_line = command[pos:end].removesuffix("\r")
        pos = n if nl == -1 else nl + 1
        candidate = body_line.lstrip("\t") if spec.strip_tabs else body_line
        if candidate == spec.tag:
            return pos, _Heredoc(quoted=spec.quoted, body="\n".join(body_lines))
        body_lines.append(candidate)
    return pos, _Heredoc(quoted=False, body="")


def _shell_tokens(command: str) -> list[_Token]:
    """Split ``command`` into quote-aware tokens and one-token operators."""
    tokens: list[_Token] = []
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        if ch in " \t\r":
            i += 1
            continue
        if ch == "#":
            nl = command.find("\n", i + 1)
            i = n if nl == -1 else nl
            continue
        if ch in _SEPARATORS:
            start = i
            while i < n and command[i] in _SEPARATORS:
                i += 1
            tokens.append(_Token(command[start:i], operator=True))
            continue
        token, i = _read_word_token(command, i)
        if token is not None:
            tokens.append(token)
    return tokens


def _read_word_token(command: str, i: int) -> tuple[_Token | None, int]:
    """Read one shell word starting at ``i``, tracking unescaped expansions."""
    buf: list[str] = []
    expandable = False
    n = len(command)
    while i < n and command[i] not in _WORD_BREAKS:
        ch = command[i]
        if ch == "'":
            end = _consume_single_quote(command, i)
            buf.append(command[i + 1 : end - 1])
            i = end
            continue
        if ch == '"':
            part, part_exp, i = _read_double_quoted(command, i + 1)
            buf.append(part)
            expandable |= part_exp
            continue
        if ch == "\\":
            escaped, i = _read_escape(command, i)
            if escaped is not None:
                buf.append(escaped)
            continue
        if (end := _consume_dollar_span(command, i)) is not None:
            buf.append(command[i:end])
            expandable = True
            i = end
            continue
        expandable |= _is_expansion_at(command, i)
        buf.append(ch)
        i += 1
    if not buf:
        return None, i
    return _Token("".join(buf), expandable=expandable), i


def _read_double_quoted(command: str, i: int) -> tuple[str, bool, int]:
    buf: list[str] = []
    expandable = False
    n = len(command)
    while i < n:
        ch = command[i]
        if ch == '"':
            return "".join(buf), expandable, i + 1
        if ch == "\\":
            escaped, i = _read_escape(command, i, in_double_quotes=True)
            if escaped is not None:
                buf.append(escaped)
            continue
        if command.startswith("$(", i):
            end = _consume_cmd_subst(command, i)
            buf.append(command[i:end])
            expandable = True
            i = end
            continue
        expandable |= _is_expansion_at(command, i, in_quotes=True)
        buf.append(ch)
        i += 1
    raise ValueError("No closing double quotation")


def _consume_single_quote(command: str, pos: int) -> int:
    end = command.find("'", pos + 1)
    if end == -1:
        raise ValueError("No closing single quotation")
    return end + 1


def _consume_ansi_c_quote(command: str, pos: int) -> int:
    """Return index after closing ``'`` of an ANSI-C ``$'...'`` string."""
    i, n = pos + 2, len(command)
    while i < n:
        ch = command[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "'":
            return i + 1
        i += 1
    raise ValueError("No closing ANSI-C quotation")


def _consume_cmd_subst(command: str, pos: int) -> int:
    """Return index after closing ``)`` of a ``$(...)`` substitution."""
    if (heredoc := _HEREDOC.match(command, pos)) is not None:
        return heredoc.end()
    i, n, depth = pos + 2, len(command), 1
    while i < n:
        i, delta = _step_cmd_subst(command, i)
        depth += delta
        if depth == 0:
            return i
    raise ValueError("Unterminated command substitution")


def _step_cmd_subst(command: str, i: int) -> tuple[int, int]:
    ch = command[i]
    if ch == "\\":
        return i + 2, 0
    if ch == "#" and (i == 0 or command[i - 1] in _WORD_BREAKS):
        nl = command.find("\n", i + 1)
        return (len(command) if nl == -1 else nl), 0
    if ch == "'":
        return _consume_single_quote(command, i), 0
    if ch == '"':
        _, _, end = _read_double_quoted(command, i + 1)
        return end, 0
    if (end := _consume_dollar_span(command, i)) is not None:
        return end, 0
    if ch == "(":
        return i + 1, 1
    if ch == ")":
        return i + 1, -1
    return i + 1, 0


def _consume_dollar_span(command: str, pos: int) -> int | None:
    if command.startswith("$'", pos):
        return _consume_ansi_c_quote(command, pos)
    if command.startswith("$(", pos):
        return _consume_cmd_subst(command, pos)
    return None


def _read_escape(
    command: str, i: int, *, in_double_quotes: bool = False
) -> tuple[str | None, int]:
    """Consume a backslash escape at ``i``; return ``(text_or_none, next_i)``."""
    n = len(command)
    if i + 1 >= n:
        return "\\", i + 1
    nxt = command[i + 1]
    if nxt == "\n":
        return None, i + 2
    if nxt == "\r" and i + 2 < n and command[i + 2] == "\n":
        return None, i + 3
    if in_double_quotes and nxt not in _DOUBLE_QUOTE_ESCAPES:
        return "\\", i + 1
    return nxt, i + 2


def _is_expansion_at(command: str, i: int, *, in_quotes: bool = False) -> bool:
    ch = command[i]
    if ch == "`":
        return True
    if ch != "$" or i + 1 >= len(command):
        return False
    if not in_quotes and command[i + 1] in ("'", '"'):
        return True
    return _EXPANSION_NEXT.match(command, i + 1) is not None


def _gh_invocations(
    tokens: list[_Token], heredocs: dict[str, _Heredoc]
) -> list[_GhCall]:
    """Return each command-position ``gh`` call with its args and stdin heredoc."""
    calls: list[_GhCall] = []
    at_cmd = True
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if _is_cmd_separator(token):
            at_cmd = not token.value.endswith(")")
            i += 1
            continue
        if at_cmd and not token.operator and _ENV_ASSIGN.match(token.value):
            i += 1
            continue
        if (
            at_cmd
            and not token.operator
            and (token.value == "gh" or token.value.endswith("/gh"))
        ):
            call, i, at_cmd = _collect_gh_call(tokens, i + 1, heredocs)
            calls.append(call)
            continue
        at_cmd = False
        i += 1
    return calls


def _collect_gh_call(
    tokens: list[_Token], i: int, heredocs: dict[str, _Heredoc]
) -> tuple[_GhCall, int, bool]:
    args: list[_Token] = []
    heredoc: _Heredoc | None = None
    while i < len(tokens):
        arg = tokens[i]
        if _is_cmd_separator(arg):
            return _GhCall(args, heredoc), i + 1, not arg.value.endswith(")")
        if (
            arg.operator
            and arg.value == "<<"
            and i + 1 < len(tokens)
            and tokens[i + 1].value in heredocs
        ):
            heredoc = heredocs[tokens[i + 1].value]
            i += 2
            continue
        if arg.operator:
            i += 2 if i + 1 < len(tokens) and not tokens[i + 1].operator else 1
            continue
        args.append(arg)
        i += 1
    return _GhCall(args, heredoc), i, False


def _call_bodies(args: list[_Token]) -> list[_Body]:
    stripped = _strip_global_flags(args)
    match [tok.value for tok in stripped[:2]]:
        case ["pr", "comment" | "review"] | ["issue", "comment"]:
            return _cli_bodies(stripped[2:])
        case ["api", *_]:
            return _api_bodies(stripped[1:])
        case _:
            return []


def _strip_global_flags(args: list[_Token]) -> list[_Token]:
    """Skip leading global ``gh`` flags such as ``-R`` / ``--repo`` / ``--hostname``."""
    i = 0
    while i < len(args):
        arg = args[i].value
        if arg in ("-R", "--repo", "--hostname"):
            i += 2
            continue
        if arg.startswith(("--repo=", "--hostname=")) or (
            arg.startswith("-R") and len(arg) > 2
        ):
            i += 1
            continue
        break
    return args[i:]


def _cli_bodies(args: list[_Token]) -> list[_Body]:
    """Body sources of ``gh pr comment``, ``gh pr review`` or ``gh issue comment``."""
    bodies: list[_Body] = []
    i = 0
    while i < len(args):
        flag, inline = _split_flag(args[i])
        if flag not in ("-b", "--body", "-F", "--body-file"):
            i += 1
            continue
        token, i = _flag_value(args, i, inline)
        if token is None:
            continue
        if flag in ("-b", "--body"):
            bodies.append(
                _LiteralBody("--body", token.value, expandable=token.expandable)
            )
        elif not token.expandable:
            bodies.append(_FileBody(f"file {token.value}", token.value))
    return bodies


def _api_bodies(args: list[_Token]) -> list[_Body]:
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


def _parse_api_args(args: list[_Token]) -> _ApiRequest:
    endpoint: str | None = None
    method: str | None = None
    fields: list[_ApiField] = []
    inputs: list[_Token] = []
    i = 0
    while i < len(args):
        token = args[i]
        flag, inline = _split_flag(token)
        if flag not in _API_VALUE_FLAGS:
            if not token.value.startswith("-") and endpoint is None:
                endpoint = token.value
            i += 1
            continue
        val_tok, i = _flag_value(args, i, inline)
        val = val_tok or _Token("")
        match flag:
            case "-X" | "--method":
                method = val.value.upper()
            case "-f" | "--raw-field" | "-F" | "--field":
                key, _, field_value = val.value.partition("=")
                fields.append(
                    _ApiField(flag, key, field_value, expandable=val.expandable)
                )
            case "--input":
                inputs.append(val)
    return _ApiRequest(endpoint, method, fields, inputs)


def _rest_comment_bodies(fields: list[_ApiField], inputs: list[_Token]) -> list[_Body]:
    bodies: list[_Body] = [
        _FileBody(f"--input {tok.value}", tok.value, is_json=True)
        for tok in inputs
        if not tok.expandable
    ]
    for field in fields:
        if field.key != "body" and not field.key.endswith("[body]"):
            continue
        if field.flag in ("-F", "--field") and field.value.startswith("@"):
            if not field.expandable:
                bodies.append(_FileBody(f"field-file {field.key}", field.value[1:]))
        else:
            bodies.append(
                _LiteralBody(
                    f"field {field.key}", field.value, expandable=field.expandable
                )
            )
    return bodies


def _graphql_bodies(fields: list[_ApiField], inputs: list[_Token]) -> list[_Body]:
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
    return [_GraphqlBody(tuple(fields))]


def _is_unsigned(body: _Body, command: str, cwd: str, heredoc: _Heredoc | None) -> bool:
    """Whether ``body`` certainly lacks the signature once the shell runs."""
    match body:
        case _FileBody(path=path, is_json=is_json):
            return _is_unsigned_file(path, is_json, command, cwd, heredoc)
        case _GraphqlBody(fields=fields):
            resolved = [_literal_text(f.value, expandable=f.expandable) for f in fields]
            if any(text is None for text in resolved):
                return False
            return not any(has_agent_signature(t) for t in resolved if t is not None)
        case _LiteralBody(value=value, expandable=expandable):
            text = _literal_text(value, expandable=expandable)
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
        return (pathlib.Path(cwd) / pathlib.Path(path).expanduser()).read_text(
            encoding="utf-8"
        )
    except OSError, RuntimeError, UnicodeDecodeError:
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


def _literal_text(value: str, *, expandable: bool) -> str | None:
    """Return the text the shell passes for ``value``, or ``None`` if unknown."""
    if not expandable:
        return value
    heredoc = _HEREDOC.fullmatch(value.strip())
    if heredoc is None:
        return None
    text = heredoc["text"] or ""
    if heredoc["q"]:
        return text
    return None if _EXPANSION.search(text) else text


def _flag_value(
    args: list[_Token], index: int, inline: _Token | None
) -> tuple[_Token | None, int]:
    if inline is not None:
        return inline, index + 1
    return (args[index + 1] if index + 1 < len(args) else None), index + 2


def _split_flag(token: _Token) -> tuple[str, _Token | None]:
    arg = token.value
    if arg.startswith("--"):
        flag, eq, inline = arg.partition("=")
        if eq:
            return flag, _Token(inline, expandable=token.expandable)
        return flag, None
    if arg.startswith("-") and len(arg) > 2:
        return arg[:2], _Token(arg[2:], expandable=token.expandable)
    return arg, None


def _is_cmd_separator(token: _Token) -> bool:
    return token.operator and set(token.value) <= _CMD_SEPARATORS


def _resolve_host(host: str | None) -> str:
    try:
        if host is not None:
            return validate_github_host(host) if host else DEFAULT_GITHUB_HOST
        return resolve_github_host(os.environ)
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
class _Token:
    value: str
    expandable: bool = False
    operator: bool = False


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
    args: list[_Token]
    heredoc: _Heredoc | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class _ApiField:
    flag: str
    key: str
    value: str
    expandable: bool = False


@dataclasses.dataclass(frozen=True, slots=True)
class _ApiRequest:
    endpoint: str | None
    method: str | None
    fields: list[_ApiField]
    inputs: list[_Token]


@dataclasses.dataclass(frozen=True, slots=True)
class _LiteralBody:
    source: str
    value: str
    expandable: bool = False


@dataclasses.dataclass(frozen=True, slots=True)
class _FileBody:
    source: str
    path: str
    is_json: bool = False


@dataclasses.dataclass(frozen=True, slots=True)
class _GraphqlBody:
    fields: tuple[_ApiField, ...]
    source: str = "graphql"


type _Body = _LiteralBody | _FileBody | _GraphqlBody

_MAYBE_COMMENT = re.compile(r"\bgh\b.*\b(?:comment|review|api)\b", re.DOTALL)
_SEPARATORS = frozenset("();<>|&\n")
_WORD_BREAKS = _SEPARATORS | frozenset(" \t\r")
_CMD_SEPARATORS = frozenset("();|&\n")
_DOUBLE_QUOTE_ESCAPES = frozenset('$`"\\')
_ENV_ASSIGN = re.compile(r"^[A-Za-z_]\w*=")
_EXPANSION_NEXT = re.compile(r"[({\w@*#?!$-]")
_EXPANSION = re.compile(rf"\${_EXPANSION_NEXT.pattern}|`")
_HEREDOC = re.compile(
    r"\$\(\s*cat\s*<<-?\s*(?P<q>['\"]?)(?P<tag>\w+)(?P=q)[ \t]*\r?\n"
    r"(?:(?P<text>.*?)\r?\n)?[ \t]*(?P=tag)[ \t]*(?:\r?\n)?[ \t]*\)",
    re.DOTALL,
)
_HEREDOC_OPENER = re.compile(
    r"<<(?P<dash>-?)[ \t]*"
    r"(?:(?P<q>['\"])(?P<qtag>[A-Za-z_]\w*)(?P=q)|(?P<esc>\\)?(?P<tag>[A-Za-z_]\w*))"
    r"(?=$|[ \t\r\n;|&)><])"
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
_MAYBE_PR_CREATE = re.compile(r"\bgh\b.*\bpr\b.*\b(?:create|new)\b", re.DOTALL)
