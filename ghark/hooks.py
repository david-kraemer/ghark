"""Claude Code hooks: keep Claude's comments signed, and watch the PRs it opens.

Hooks run as short-lived processes on matching tool calls, so this module
uses the standard library only.
"""

import dataclasses
import io
import json
import os
import pathlib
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
    resolve_github_host,
    validate_github_host,
)

__all__ = ["signature_hook", "subscribe_context", "subscribe_hook", "unsigned_comment"]

SIGNATURE_LINE = "🤖 Generated with [Claude Code](https://claude.com/claude-code)"
SUBSCRIBE_TOOL = "mcp__ghark__subscribe"


# --- PreToolUse: refuse unsigned GitHub comments -----------------------------
#
# Fail-open advisory guard: bodies that cannot be read with confidence (shell
# variables, command substitutions, pipes, missing files, exotic Bash syntax)
# are allowed so legitimate work is never stalled.


def signature_hook() -> None:
    """Run the PreToolUse hook: read the tool call on stdin, deny if unsigned."""
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        command = payload["tool_input"]["command"]
        raw_cwd = payload.get("cwd")
    except (ValueError, KeyError, TypeError):
        return
    if payload.get("tool_name") != "Bash" or not isinstance(command, str):
        return
    cwd = raw_cwd if isinstance(raw_cwd, str) and raw_cwd else str(pathlib.Path.cwd())
    if (problem := unsigned_comment(command, cwd)) is None:
        return
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": _denial_reason(problem),
                }
            }
        )
    )


def unsigned_comment(command: str, cwd: str) -> str | None:
    """Describe the first unsigned GitHub comment body ``command`` would post."""
    if not _MAYBE_COMMENT.search(command):
        return None
    stripped, heredocs = _extract_heredocs(command)
    tokens = _shell_tokens(stripped)
    if tokens is None:
        return None
    for args, stdin_heredoc in _gh_invocations(tokens, heredocs):
        for body in _call_bodies(args):
            if _is_unsigned(body, stripped, cwd, stdin_heredoc, heredocs):
                return body.source
    return None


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


# --- PostToolUse: subscribe to the PRs Claude opens ---------------------------


def subscribe_hook() -> None:
    """Run the PostToolUse hook that reminds Claude to watch a new PR."""
    try:
        event = json.load(sys.stdin)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return
    context = subscribe_context(event) if isinstance(event, dict) else None
    if context is None:
        return
    json.dump(
        {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": context,
            }
        },
        sys.stdout,
    )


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


def _is_pr_create_command(command: str) -> bool:
    if not _MAYBE_PR_CREATE.search(command):
        return False
    stripped, heredocs = _extract_heredocs(command)
    tokens = _shell_tokens(stripped)
    if tokens is None:
        return False
    for args, _ in _gh_invocations(tokens, heredocs):
        cmd = _strip_global_flags(args)
        if [tok.value for tok in cmd[:2]] in (["pr", "create"], ["pr", "new"]):
            return True
    return False


# --- Internal records ---------------------------------------------------------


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
class _ApiField:
    flag: str
    key: str
    value: str
    expandable: bool = False


@dataclasses.dataclass(frozen=True, slots=True)
class _Body:
    source: str
    value: str
    kind: str = "literal"
    expandable: bool = False
    fields: tuple[_ApiField, ...] = ()


# --- Lightweight heredoc & shlex tokenization ---------------------------------


def _extract_heredocs(command: str) -> tuple[str, dict[str, _Heredoc]]:
    """Replace ``$(cat <<...)`` and top-level stdin heredocs with placeholders."""
    heredocs: dict[str, _Heredoc] = {}

    def _replace_cmd_heredoc(match: re.Match[str]) -> str:
        key = f"__GHARK_HEREDOC_{len(heredocs)}__"
        text = match["text"] or ""
        if match["dash"]:
            text = "\n".join(line.lstrip("\t") for line in text.splitlines())
        heredocs[key] = _Heredoc(bool(match["q"] or match["esc"]), text)
        return key

    text = _CMD_HEREDOC.sub(_replace_cmd_heredoc, command)
    lines = text.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        pending: list[tuple[str, str, bool, bool]] = []
        out.append(_replace_stdin_openers(line, heredocs, pending))
        i += 1
        for key, tag, strip_tabs, quoted in pending:
            i, heredocs[key] = _consume_heredoc_lines(lines, i, tag, strip_tabs, quoted)
    return "\n".join(out), heredocs


def _replace_stdin_openers(
    line: str,
    heredocs: dict[str, _Heredoc],
    pending: list[tuple[str, str, bool, bool]],
) -> str:
    def _replace(match: re.Match[str]) -> str:
        if re.search(r"(?:^|[ \t])#", line[: match.start()]):
            return match.group(0)
        key = f"__GHARK_HEREDOC_{len(heredocs) + len(pending)}__"
        tag = match.group("qtag") or match.group("tag")
        strip_tabs = bool(match.group("dash"))
        quoted = bool(match.group("q") or match.group("esc"))
        pending.append((key, tag, strip_tabs, quoted))
        return f"<<{key}"

    return _HEREDOC_OPENER.sub(_replace, line)


def _consume_heredoc_lines(
    lines: list[str], index: int, tag: str, strip_tabs: bool, quoted: bool
) -> tuple[int, _Heredoc]:
    body_lines: list[str] = []
    while index < len(lines):
        candidate = lines[index].lstrip("\t") if strip_tabs else lines[index]
        index += 1
        if candidate == tag:
            return index, _Heredoc(quoted, "\n".join(body_lines))
        body_lines.append(candidate)
    return index, _Heredoc(False, "")


def _shell_tokens(command: str) -> list[_Token] | None:
    """Tokenize ``command`` with stdlib ``shlex``; return ``None`` on syntax error."""
    stream = io.StringIO(command)
    lexer = shlex.shlex(stream, posix=True, punctuation_chars="();<>|&\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    tokens: list[_Token] = []
    try:
        while True:
            start = stream.tell() - len(getattr(lexer, "_pushback_chars", ()))
            value = lexer.get_token()
            if value is None:
                break
            end = stream.tell() - len(getattr(lexer, "_pushback_chars", ()))
            raw = command[start:end].strip(" \t\r")
            if value != "\n" and raw.lstrip().startswith("#") and "\n" in raw:
                tokens.append(_Token("\n", operator=True))
                raw = raw.rsplit("\n", 1)[-1].strip(" \t\r")
            operator = bool(raw) and set(raw) <= _SEPARATORS
            if not operator and raw.count("$(") > raw.count(")"):
                return None  # Nested/quoted $(...) cannot be safely parsed; fail open.
            tokens.append(
                _Token(
                    value,
                    expandable=not operator and _has_unquoted_expansion(raw),
                    operator=operator,
                )
            )
    except ValueError:
        return None
    return tokens


def _has_unquoted_expansion(raw: str) -> bool:
    """Whether ``raw`` contains an unescaped ``$``/backtick outside single quotes."""

    def _keep_double(match: re.Match[str]) -> str:
        inner = match.group(1)
        return re.sub(r"\\.", "", inner) if inner is not None else ""

    return bool(_EXPANSION.search(_SHELL_QUOTES.sub(_keep_double, raw)))


# --- gh invocation & body extraction ------------------------------------------


def _gh_invocations(
    tokens: list[_Token], heredocs: dict[str, _Heredoc]
) -> list[tuple[list[_Token], _Heredoc | None]]:
    """Return each command-position ``gh`` call as ``(args, stdin_heredoc)``."""
    calls: list[tuple[list[_Token], _Heredoc | None]] = []
    at_cmd, i = True, 0
    while i < len(tokens):
        token = tokens[i]
        if token.operator and set(token.value) <= _CMD_SEPARATORS:
            at_cmd = not token.value.endswith(")")
            i += 1
        elif at_cmd and not token.operator and _ENV_ASSIGN.match(token.value):
            i += 1
        elif (
            at_cmd
            and not token.operator
            and (token.value == "gh" or token.value.endswith("/gh"))
        ):
            args, heredoc, i, at_cmd = _collect_gh_call(tokens, i + 1, heredocs)
            calls.append((args, heredoc))
        else:
            at_cmd = False
            i += 1
    return calls


def _collect_gh_call(
    tokens: list[_Token], i: int, heredocs: dict[str, _Heredoc]
) -> tuple[list[_Token], _Heredoc | None, int, bool]:
    args: list[_Token] = []
    heredoc: _Heredoc | None = None
    while i < len(tokens):
        arg = tokens[i]
        if arg.operator and set(arg.value) <= _CMD_SEPARATORS:
            return args, heredoc, i + 1, not arg.value.endswith(")")
        if (
            arg.operator
            and arg.value == "<<"
            and i + 1 < len(tokens)
            and tokens[i + 1].value in heredocs
        ):
            heredoc = heredocs[tokens[i + 1].value]
            i += 2
        elif arg.operator:
            i += 2 if i + 1 < len(tokens) and not tokens[i + 1].operator else 1
        else:
            args.append(arg)
            i += 1
    return args, heredoc, i, False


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
    i = 0
    while i < len(args):
        arg = args[i].value
        if arg in ("-R", "--repo", "--hostname"):
            i += 2
        elif arg.startswith(("--repo=", "--hostname=")) or (
            arg.startswith("-R") and len(arg) > 2
        ):
            i += 1
        else:
            break
    return args[i:]


def _cli_bodies(args: list[_Token]) -> list[_Body]:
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
            bodies.append(_Body("--body", token.value, expandable=token.expandable))
        elif not token.expandable:
            bodies.append(_Body(f"file {token.value}", token.value, kind="file"))
    return bodies


def _api_bodies(args: list[_Token]) -> list[_Body]:
    endpoint, method, fields, inputs = _parse_api_args(args)
    if endpoint is None:
        return []
    if (method or ("POST" if fields or inputs else "GET")) != "POST":
        return []
    path = endpoint.split("?", 1)[0].strip("/")
    if path == "graphql" or path.endswith("/graphql"):
        return _graphql_bodies(fields, inputs)
    if not _COMMENT_ENDPOINT.search(path):
        return []
    return _rest_comment_bodies(fields, inputs)


def _parse_api_args(
    args: list[_Token],
) -> tuple[str | None, str | None, list[_ApiField], list[_Token]]:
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
                fields.append(_ApiField(flag, key, field_value, val.expandable))
            case "--input":
                inputs.append(val)
    return endpoint, method, fields, inputs


def _rest_comment_bodies(fields: list[_ApiField], inputs: list[_Token]) -> list[_Body]:
    bodies = [
        _Body(f"--input {tok.value}", tok.value, kind="json_file")
        for tok in inputs
        if not tok.expandable
    ]
    for field in fields:
        if field.key != "body" and not field.key.endswith("[body]"):
            continue
        if field.flag in ("-F", "--field") and field.value.startswith("@"):
            if not field.expandable:
                bodies.append(
                    _Body(f"field-file {field.key}", field.value[1:], kind="file")
                )
        else:
            bodies.append(
                _Body(f"field {field.key}", field.value, expandable=field.expandable)
            )
    return bodies


def _graphql_bodies(fields: list[_ApiField], inputs: list[_Token]) -> list[_Body]:
    has_file = any(
        f.flag in ("-F", "--field") and f.value.startswith("@") for f in fields
    )
    texts = [f.value for f in fields]
    if (
        inputs
        or has_file
        or not any(_GRAPHQL_COMMENT.search(t) for t in texts)
        or not any("body" in t for t in texts)
        or any(f.key == "query" and contains_agent_signature(f.value) for f in fields)
    ):
        return []
    return [_Body("graphql", "", kind="graphql", fields=tuple(fields))]


def _is_unsigned(
    body: _Body,
    command: str,
    cwd: str,
    stdin_heredoc: _Heredoc | None,
    heredocs: dict[str, _Heredoc],
) -> bool:
    """Whether ``body`` certainly posts a non-empty unsigned comment."""
    if body.kind in ("file", "json_file"):
        return _is_unsigned_file(
            body.value, body.kind == "json_file", command, cwd, stdin_heredoc
        )
    if body.kind == "graphql":
        resolved = [_literal_text(f.value, f.expandable, heredocs) for f in body.fields]
        if any(text is None for text in resolved):
            return False
        non_query = [
            text
            for field, text in zip(body.fields, resolved, strict=True)
            if field.key != "query" and text is not None
        ]
        if non_query and all(not text.strip() for text in non_query):
            return False
        return not any(has_agent_signature(t) for t in resolved if t is not None)
    text = _literal_text(body.value, body.expandable, heredocs)
    return _needs_signature(text)


def _needs_signature(text: str | None) -> bool:
    return text is not None and bool(text.strip()) and not has_agent_signature(text)


def _is_unsigned_file(
    path: str, is_json: bool, command: str, cwd: str, heredoc: _Heredoc | None
) -> bool:
    text = _read_body_source(path, command, cwd, heredoc)
    if text is None:
        return False
    if not is_json:
        return _needs_signature(text)
    try:
        return any(_needs_signature(body) for body in _json_bodies(json.loads(text)))
    except ValueError:
        return False


def _read_body_source(
    path: str, command: str, cwd: str, heredoc: _Heredoc | None
) -> str | None:
    if path == "-":
        return heredoc.body if heredoc is not None and heredoc.quoted else None
    if command.count(path) > 1:
        return None
    try:
        return (pathlib.Path(cwd) / pathlib.Path(path).expanduser()).read_text(
            encoding="utf-8"
        )
    except (OSError, RuntimeError, UnicodeDecodeError):
        return None


def _json_bodies(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "body" and isinstance(item, str):
                yield item
            else:
                yield from _json_bodies(item)
    elif isinstance(value, list):
        for item in value:
            yield from _json_bodies(item)


def _literal_text(
    value: str, expandable: bool, heredocs: dict[str, _Heredoc]
) -> str | None:
    if (heredoc := heredocs.get(value.strip())) is not None:
        if heredoc.quoted:
            return heredoc.body
        return None if _EXPANSION.search(heredoc.body) else heredoc.body
    return None if expandable else value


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


def _resolve_host(host: str | None) -> str:
    try:
        if host is not None:
            return validate_github_host(host) if host else DEFAULT_GITHUB_HOST
        return resolve_github_host(os.environ)
    except ValueError:
        return DEFAULT_GITHUB_HOST


def _created_pr_url(response: dict[str, Any], host: str) -> str | None:
    stdout = response.get("stdout")
    if not isinstance(stdout, str):
        return None
    pattern = re.compile(
        rf"(?<![A-Za-z0-9+.:/-])https?://(?i:{re.escape(host)})"
        r"/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]*(?![A-Za-z0-9])"
    )
    urls = pattern.findall(stdout)
    return urls[-1] if urls else None


# --- Patterns -----------------------------------------------------------------


_MAYBE_COMMENT = re.compile(r"\bgh\b.*\b(?:comment|review|api)\b", re.DOTALL)
_SEPARATORS = frozenset("();<>|&\n")
_CMD_SEPARATORS = frozenset("();|&\n")
_ENV_ASSIGN = re.compile(r"^[A-Za-z_]\w*=")
_EXPANSION = re.compile(r"\$(?:[({\w@*#?!$-]|['\"])|`")
_SHELL_QUOTES = re.compile(r"""'[^']*'|"((?:\\.|[^"\\])*)"|\\.""")
_CMD_HEREDOC = re.compile(
    r"\$\(\s*cat\s*<<(?P<dash>-?)[ \t]*(?P<q>['\"]?)(?P<esc>\\?)"
    r"(?P<tag>[A-Za-z_]\w*)(?P=q)[ \t]*\r?\n"
    r"(?:(?P<text>.*?)\r?\n)?[ \t]*(?P=tag)[ \t]*(?:\r?\n)?[ \t]*\)",
    re.DOTALL,
)
_HEREDOC_OPENER = re.compile(
    r"(?<!<)<<(?!<)(?P<dash>-?)[ \t]*"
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
