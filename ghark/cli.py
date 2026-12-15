"""Command-line interface for ghark setup, diagnostics, and stdio serving."""

import dataclasses
import json
import os
import pathlib
import shlex
import shutil
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Annotated, Any, Literal

import anyio
import typer

from .config import ghark_host
from .git import resolve_github_token
from .wake import (
    DEFAULT_TIMEOUT,
    LiveLease,
    active_leases,
    ghark_state_dir,
    write_text_atomic,
)

__all__ = [
    "DoctorCheck",
    "app",
    "doctor",
    "install_hooks",
    "install_mcp_server",
    "main",
    "run_doctor",
    "serve",
    "setup",
]

app = typer.Typer(
    name="ghark",
    help="Session-scoped GitHub pull request activity notifications over MCP.",
    add_completion=False,
    invoke_without_command=True,
)


@dataclasses.dataclass(frozen=True, slots=True)
class DoctorCheck:
    """Single diagnostic check result reported by ``ghark doctor``."""

    name: str
    status: Literal["ok", "warn", "fail"]
    detail: str


@dataclasses.dataclass(frozen=True, slots=True)
class _HookSlot:
    event: str
    binary: str
    matcher: str | None = None
    if_filter: str | None = None
    async_rewake: bool = False
    timeout: int = DEFAULT_TIMEOUT

    @property
    def key(self) -> tuple[str, str]:
        return (self.event, self.binary)

    @property
    def label(self) -> str:
        return f"{self.event}:{self.binary}"

    def matches(self, matcher: Any) -> bool:
        if self.matcher is None:
            return matcher in (None, "", "*")
        return matcher == self.matcher


@dataclasses.dataclass(frozen=True, slots=True)
class _ParsedHook:
    event: str
    binary: str
    command: str
    target: str
    legacy_uv: bool
    matcher: Any
    async_rewake: bool
    hook_type: Any = None
    valid_syntax: bool = True

    @property
    def key(self) -> tuple[str, str]:
        return (self.event, self.binary)

    @property
    def label(self) -> str:
        return f"{self.event}:{self.binary}"


def main() -> None:
    """CLI entry point; defaults to serving MCP over stdio."""
    app()


@app.callback()
def _default_to_serve(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand is None:
        serve()


@app.command()
def serve() -> None:
    """Run the ghark MCP stdio server."""
    from . import server

    server.main()


@app.command()
def setup(
    project: Annotated[
        bool,
        typer.Option(
            "--project", help="Target ./.claude/settings.json and ./.mcp.json."
        ),
    ] = False,
    settings: Annotated[
        pathlib.Path | None,
        typer.Option("--settings", help="Explicit path to Claude Code settings.json."),
    ] = None,
    timeout: Annotated[
        int,
        typer.Option("--timeout", min=1, help="Wake hook timeout in seconds."),
    ] = DEFAULT_TIMEOUT,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Print resulting config without writing files."),
    ] = False,
) -> None:
    """Idempotently install or update ghark's Claude Code hooks and MCP server."""
    cwd = pathlib.Path.cwd()
    try:
        target = _resolve_settings_target(project=project, settings=settings, cwd=cwd)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from None
    mcp_target = (
        None
        if settings is not None
        else (cwd / ".mcp.json" if project else pathlib.Path.home() / ".claude.json")
    )
    try:
        updated = install_hooks(target, timeout=timeout, dry_run=dry_run)
        mcp_updated = (
            install_mcp_server(mcp_target, dry_run=dry_run)
            if mcp_target is not None
            else None
        )
    except (ValueError, OSError) as exc:
        typer.echo(f"ghark setup failed: {exc}", err=True)
        raise typer.Exit(code=1) from None
    action = "Would write" if dry_run else "Configured"
    typer.echo(f"{action} ghark hooks in {target}:")
    for hook in _iter_ghark_hooks(updated["hooks"]):
        typer.echo(f"  {hook.event}: {hook.command}")
    if mcp_target is not None and mcp_updated is not None:
        cmd = mcp_updated["mcpServers"]["ghark"]["command"]
        typer.echo(f"{action} ghark MCP server in {mcp_target}: {cmd}")
    if dry_run:
        typer.echo("Dry run: no files were modified.")


@app.command()
def doctor(
    project: Annotated[
        bool,
        typer.Option(
            "--project", help="Inspect ./.claude/settings.json and ./.mcp.json."
        ),
    ] = False,
    settings: Annotated[
        pathlib.Path | None,
        typer.Option("--settings", help="Explicit path to Claude Code settings.json."),
    ] = None,
    offline: Annotated[
        bool,
        typer.Option("--offline", help="Skip the live GitHub API connectivity check."),
    ] = False,
) -> None:
    """Check GitHub auth, CLI tools, Claude Code hooks, MCP server, and state dir."""
    try:
        checks = run_doctor(settings_path=settings, project=project, offline=offline)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from None
    for check in checks:
        typer.echo(f"{_STATUS_LABELS[check.status]} {check.name}: {check.detail}")
    if any(check.status == "fail" for check in checks):
        raise typer.Exit(code=1)


# --- Setup & diagnostics core -------------------------------------------------


def install_hooks(
    settings_path: pathlib.Path,
    *,
    bin_dir: pathlib.Path | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Install or update ghark's 4 Claude Code hook entries in ``settings_path``."""
    if type(timeout) is not int or timeout < 1:
        raise ValueError("Hook timeout must be a positive integer.")
    existing = _load_json_object(settings_path)
    hooks_section = dict(_validated_hooks_map(existing, settings_path))
    _clean_unmanaged_hooks(hooks_section)
    for event_name, new_entries in _desired_hook_entries(bin_dir, timeout).items():
        current = hooks_section.get(event_name, [])
        hooks_section[event_name] = [*_strip_ghark_hooks(current), *new_entries]
    updated = {**existing, "hooks": hooks_section}
    if not dry_run:
        write_text_atomic(settings_path, json.dumps(updated, indent=2) + "\n")
    return updated


def install_mcp_server(
    config_path: pathlib.Path,
    *,
    bin_dir: pathlib.Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Register the ``ghark`` stdio MCP server in a Claude Code JSON config file."""
    existing = _load_json_object(config_path)
    raw_servers = existing.get("mcpServers")
    if raw_servers is None:
        servers: dict[str, Any] = {}
    elif isinstance(raw_servers, dict):
        servers = dict(raw_servers)
    else:
        raise ValueError(f"'mcpServers' in {config_path} must be a JSON object.")
    servers["ghark"] = {
        "type": "stdio",
        "command": _resolve_executable("ghark", bin_dir),
    }
    updated = {**existing, "mcpServers": servers}
    if not dry_run:
        write_text_atomic(config_path, json.dumps(updated, indent=2) + "\n")
    return updated


def run_doctor(
    *,
    settings_path: pathlib.Path | None = None,
    project: bool = False,
    offline: bool = False,
    state_dir: pathlib.Path | None = None,
    mcp_paths: Sequence[pathlib.Path] | None = None,
    api_probe: Callable[[str, str], str] | None = None,
) -> list[DoctorCheck]:
    """Run all ghark environment and configuration health checks."""
    cwd = pathlib.Path.cwd()
    targets = _resolve_doctor_targets(project=project, settings=settings_path, cwd=cwd)
    host_check, host = _check_host()
    token_check, token = _check_token(host)
    return [
        host_check,
        token_check,
        _check_api(host, token, offline=offline, api_probe=api_probe),
        _check_gh_cli(),
        _check_hooks(targets),
        _check_mcp_server(project=project, cwd=cwd, mcp_paths=mcp_paths),
        _check_state_dir(state_dir),
    ]


# --- Settings & hook helpers --------------------------------------------------


def _resolve_settings_target(
    *, project: bool, settings: pathlib.Path | None, cwd: pathlib.Path
) -> pathlib.Path:
    if project and settings is not None:
        raise ValueError("Pass either --project or --settings, not both.")
    if settings is not None:
        return settings.expanduser()
    return (cwd if project else pathlib.Path.home()) / ".claude" / "settings.json"


def _resolve_doctor_targets(
    *, project: bool, settings: pathlib.Path | None, cwd: pathlib.Path
) -> tuple[pathlib.Path, ...]:
    primary = _resolve_settings_target(project=project, settings=settings, cwd=cwd)
    if settings is not None or project:
        return (primary,)
    project_path = cwd / ".claude" / "settings.json"
    if project_path != primary and _exists_or_unreadable(project_path):
        return (primary, project_path)
    return (primary,)


def _exists_or_unreadable(path: pathlib.Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return True


def _load_json_object(path: pathlib.Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"Could not read {path}: {exc}") from exc
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a top-level JSON object.")
    return data


def _validated_hooks_map(
    settings: Mapping[str, Any], path: pathlib.Path
) -> Mapping[str, Any]:
    raw_hooks = settings.get("hooks")
    if raw_hooks is None:
        return {}
    if not isinstance(raw_hooks, dict):
        raise ValueError(f"'hooks' in {path} must be a JSON object.")
    for event_name in _MANAGED_HOOK_EVENTS:
        if event_name in raw_hooks and not isinstance(raw_hooks[event_name], list):
            raise ValueError(f"'hooks.{event_name}' in {path} must be a JSON list.")
    return raw_hooks


def _desired_hook_entries(
    bin_dir: pathlib.Path | None, timeout: int
) -> dict[str, list[dict[str, Any]]]:
    entries: dict[str, list[dict[str, Any]]] = {e: [] for e in _MANAGED_HOOK_EVENTS}
    for slot in _HOOK_SLOTS:
        hook_timeout = timeout if slot.async_rewake else slot.timeout
        executable = _hook_executable(slot.binary, bin_dir)
        hook: dict[str, Any] = {"type": "command"}
        if slot.if_filter is not None:
            hook["if"] = slot.if_filter
        hook["command"] = (
            f"{executable} {hook_timeout}" if slot.async_rewake else executable
        )
        if slot.async_rewake:
            hook["asyncRewake"] = True
        hook["timeout"] = hook_timeout
        group: dict[str, Any] = {"hooks": [hook]}
        if slot.matcher is not None:
            group = {"matcher": slot.matcher, "hooks": [hook]}
        entries[slot.event].append(group)
    return entries


def _resolve_executable(name: str, bin_dir: pathlib.Path | None) -> str:
    if bin_dir is not None:
        return str(bin_dir / name)
    sibling = pathlib.Path(sys.executable).parent / name
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return str(sibling)
    if found := shutil.which(name):
        return os.path.normpath(pathlib.Path(found).absolute())
    return str(sibling)


def _hook_executable(name: str, bin_dir: pathlib.Path | None) -> str:
    return shlex.quote(_resolve_executable(name, bin_dir))


def _clean_unmanaged_hooks(hooks_section: dict[str, Any]) -> None:
    for event_name in list(hooks_section):
        if event_name in _MANAGED_HOOK_EVENTS or not isinstance(
            entries := hooks_section[event_name], list
        ):
            continue
        cleaned = _strip_ghark_hooks(entries)
        if cleaned == entries:
            continue
        if cleaned:
            hooks_section[event_name] = cleaned
        else:
            del hooks_section[event_name]


def _strip_ghark_hooks(entries: Sequence[Any]) -> list[Any]:
    kept: list[Any] = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(
            raw_hooks := entry.get("hooks"), list
        ):
            kept.append(entry)
            continue
        remaining = [h for h in raw_hooks if _parse_ghark_hook(h) is None]
        if len(remaining) == len(raw_hooks):
            kept.append(entry)
        elif remaining:
            kept.append({**entry, "hooks": remaining})
    return kept


def _iter_ghark_hooks(hooks: Mapping[str, Any]) -> Iterator[_ParsedHook]:
    for event_name, entries in hooks.items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(
                raw_hooks := entry.get("hooks"), list
            ):
                continue
            matcher = entry.get("matcher")
            for hook in raw_hooks:
                parsed = _parse_ghark_hook(hook, event=event_name, matcher=matcher)
                if parsed is not None:
                    yield parsed


def _parse_ghark_hook(
    hook: Any, *, event: str = "", matcher: Any = None
) -> _ParsedHook | None:
    if not isinstance(hook, dict) or not isinstance(
        command := hook.get("command"), str
    ):
        return None
    valid_syntax = True
    try:
        tokens = shlex.split(command)
    except ValueError:
        valid_syntax = False
        tokens = command.split()
    binary = next(
        (
            pathlib.Path(tok).name
            for tok in tokens
            if "=" not in tok and pathlib.Path(tok).name in _GHARK_HOOK_BINARIES
        ),
        None,
    )
    if not tokens or binary is None:
        return None
    return _ParsedHook(
        event=event,
        binary=binary,
        command=command,
        target=tokens[0],
        legacy_uv=pathlib.Path(tokens[0]).name == "uv",
        matcher=matcher,
        async_rewake=hook.get("asyncRewake") is True,
        hook_type=hook.get("type"),
        valid_syntax=valid_syntax,
    )


# --- Doctor checks ------------------------------------------------------------


def _check_host() -> tuple[DoctorCheck, str | None]:
    try:
        host = ghark_host()
    except ValueError as exc:
        return DoctorCheck("github_host", "fail", str(exc)), None
    return DoctorCheck("github_host", "ok", host), host


def _check_token(host: str | None) -> tuple[DoctorCheck, str | None]:
    if host is None:
        return (
            DoctorCheck(
                "github_token", "fail", "Skipped because GitHub host is invalid."
            ),
            None,
        )
    try:
        token, source = resolve_github_token(host=host)
    except (RuntimeError, ValueError) as exc:
        return DoctorCheck("github_token", "fail", str(exc)), None
    return DoctorCheck("github_token", "ok", f"Resolved from {source}"), token


def _check_api(
    host: str | None,
    token: str | None,
    *,
    offline: bool,
    api_probe: Callable[[str, str], str] | None,
) -> DoctorCheck:
    if offline:
        return DoctorCheck("github_api", "ok", "Skipped (--offline).")
    if host is None or token is None:
        return DoctorCheck("github_api", "warn", "Skipped (no valid GitHub token).")
    probe = _probe_viewer_login if api_probe is None else api_probe
    try:
        login = probe(token, host)
    except Exception as exc:
        detail = str(exc).replace(token, "<redacted>") if token else str(exc)
        return DoctorCheck(
            "github_api", "fail", f"API check failed for {host}: {detail}"
        )
    return DoctorCheck("github_api", "ok", f"Authenticated to {host} as @{login}")


def _probe_viewer_login(token: str, host: str) -> str:
    from .gh import GitHubClient

    async def _fetch() -> str:
        client = GitHubClient(token, host=host)
        try:
            return await client.viewer_login()
        finally:
            await client.close()

    return anyio.run(_fetch)


def _check_gh_cli() -> DoctorCheck:
    if path := shutil.which("gh"):
        return DoctorCheck("gh_cli", "ok", f"Found at {path}")
    return DoctorCheck(
        "gh_cli",
        "warn",
        "gh CLI not found on PATH (needed for PR replies and gh auth token).",
    )


def _check_hooks(targets: Sequence[pathlib.Path]) -> DoctorCheck:
    reports: list[tuple[pathlib.Path, set[tuple[str, str]], list[str], bool]] = []
    for path in targets:
        try:
            reports.append(_inspect_hooks_file(path))
        except ValueError as exc:
            return DoctorCheck("hooks", "fail", str(exc))
    if issues := [issue for _, _, file_issues, _ in reports for issue in file_issues]:
        return DoctorCheck("hooks", "fail", f"{'; '.join(issues)}; run 'ghark setup'.")
    complete = [p for p, slots, _, _ in reports if slots >= _REQUIRED_SLOTS]
    if not complete:
        return DoctorCheck("hooks", "warn", _missing_hooks_detail(reports))
    wired_in = ", ".join(str(p) for p in complete)
    if legacy := [p for p, _, _, is_legacy in reports if is_legacy]:
        legacy_in = ", ".join(str(p) for p in legacy)
        return DoctorCheck(
            "hooks",
            "warn",
            f"All 4 hooks wired in {wired_in}, but legacy 'uv run' hooks found "
            f"in {legacy_in}; run 'ghark setup' to switch to direct scripts.",
        )
    return DoctorCheck("hooks", "ok", f"All 4 ghark hooks wired in {wired_in}.")


def _inspect_hooks_file(
    path: pathlib.Path,
) -> tuple[pathlib.Path, set[tuple[str, str]], list[str], bool]:
    hooks = _validated_hooks_map(_load_json_object(path), path)
    valid_slots: set[tuple[str, str]] = set()
    issues: list[str] = []
    legacy_uv = False
    for parsed in _iter_ghark_hooks(hooks):
        legacy_uv = legacy_uv or parsed.legacy_uv
        if entry_issues := _validate_hook(parsed, path):
            issues.extend(entry_issues)
        else:
            valid_slots.add(parsed.key)
    return path, valid_slots, issues, legacy_uv


def _validate_hook(parsed: _ParsedHook, path: pathlib.Path) -> list[str]:
    slot = _SLOT_BY_KEY.get(parsed.key)
    if slot is None:
        return [f"{path}: unexpected hook slot {parsed.label}"]
    issues: list[str] = []
    if parsed.hook_type != "command":
        issues.append(
            f"{path}: {slot.label} has type {parsed.hook_type!r} (expected 'command')"
        )
    if not parsed.valid_syntax:
        issues.append(f"{path}: {slot.label} has invalid command quoting")
    if not _is_executable_target(parsed.target):
        issues.append(
            f"{path}: {slot.label} target is missing or not executable "
            f"({parsed.target})"
        )
    if slot.async_rewake and not parsed.async_rewake:
        issues.append(f"{path}: {slot.label} is missing asyncRewake: true")
    if not slot.matches(parsed.matcher):
        expected = "omitted or '*'" if slot.matcher is None else repr(slot.matcher)
        issues.append(
            f"{path}: {slot.label} has matcher {parsed.matcher!r} (expected {expected})"
        )
    return issues


def _missing_hooks_detail(
    reports: Sequence[tuple[pathlib.Path, set[tuple[str, str]], list[str], bool]],
) -> str:
    def _missing(slots: set[tuple[str, str]]) -> str:
        return ", ".join(s.label for s in _HOOK_SLOTS if s.key not in slots)

    if len(reports) == 1:
        path, slots, _, _ = reports[0]
        return f"Missing hook(s) ({_missing(slots)}) in {path}; run 'ghark setup'."
    per_file = "; ".join(f"{p} missing {_missing(s)}" for p, s, _, _ in reports)
    return (
        f"Incomplete hook wiring (no single settings file has all 4 hooks): "
        f"{per_file}; run 'ghark setup'."
    )


def _check_mcp_server(
    *,
    project: bool,
    cwd: pathlib.Path,
    mcp_paths: Sequence[pathlib.Path] | None,
) -> DoctorCheck:
    paths = (
        tuple(mcp_paths)
        if mcp_paths is not None
        else (
            (cwd / ".mcp.json", pathlib.Path.home() / ".claude.json")
            if project
            else (pathlib.Path.home() / ".claude.json", cwd / ".mcp.json")
        )
    )
    found: list[str] = []
    issues: list[str] = []
    for path in paths:
        try:
            data = _load_json_object(path)
        except ValueError as exc:
            return DoctorCheck("mcp_server", "fail", str(exc))
        for label, entry in _mcp_ghark_entries(path, data, cwd=cwd, project=project):
            command = entry.get("command") if isinstance(entry, dict) else None
            if not isinstance(command, str) or not _is_executable_target(command):
                issues.append(
                    f"{label} command is missing or not executable ({command!r})"
                )
            else:
                found.append(label)
    if issues:
        return DoctorCheck("mcp_server", "fail", "; ".join(issues))
    if found:
        return DoctorCheck("mcp_server", "ok", f"Registered in {', '.join(found)}.")
    return DoctorCheck(
        "mcp_server",
        "warn",
        "ghark MCP server not registered in Claude Code config; run 'ghark setup'.",
    )


def _mcp_ghark_entries(
    path: pathlib.Path,
    data: Mapping[str, Any],
    *,
    cwd: pathlib.Path,
    project: bool,
) -> list[tuple[str, Any]]:
    matches: list[tuple[str, Any]] = []
    is_user_claude = path.name == ".claude.json"
    if not (project and is_user_claude):
        servers = data.get("mcpServers")
        if isinstance(servers, dict) and "ghark" in servers:
            matches.append((str(path), servers["ghark"]))
    if is_user_claude and isinstance(projects := data.get("projects"), dict):
        project_entry = projects.get(str(cwd))
        if (
            isinstance(project_entry, dict)
            and isinstance(local_servers := project_entry.get("mcpServers"), dict)
            and "ghark" in local_servers
        ):
            matches.append((f"{path} (project {cwd})", local_servers["ghark"]))
    return matches


def _is_executable_target(target: str) -> bool:
    if not target:
        return False
    has_sep = os.sep in target or (os.altsep is not None and os.altsep in target)
    if has_sep:
        try:
            path = pathlib.Path(target).expanduser()
            return path.is_file() and os.access(path, os.X_OK)
        except (OSError, RuntimeError):
            return False
    return shutil.which(target) is not None


def _check_state_dir(state_dir: pathlib.Path | None) -> DoctorCheck:
    directory = ghark_state_dir() if state_dir is None else state_dir
    try:
        return _inspect_state_dir(directory)
    except OSError as exc:
        return DoctorCheck("state_dir", "fail", f"Could not access {directory}: {exc}")


def _inspect_state_dir(directory: pathlib.Path) -> DoctorCheck:
    if directory.exists():
        if not directory.is_dir():
            return DoctorCheck(
                "state_dir", "fail", f"{directory} exists but is not a directory."
            )
        if not os.access(directory, os.W_OK | os.X_OK):
            return DoctorCheck("state_dir", "fail", f"{directory} is not writable.")
        leases = active_leases(state_dir=directory)
        return DoctorCheck(
            "state_dir", "ok", f"{directory} (writable; {_format_leases(leases)})"
        )
    if directory.is_symlink():
        return DoctorCheck("state_dir", "fail", f"{directory} is a dangling symlink.")
    parent = next((p for p in directory.parents if p.exists()), None)
    if (
        parent is None
        or not parent.is_dir()
        or not os.access(parent, os.W_OK | os.X_OK)
    ):
        return DoctorCheck(
            "state_dir",
            "fail",
            f"Cannot create {directory} (parent {parent} is not writable).",
        )
    return DoctorCheck(
        "state_dir",
        "ok",
        f"{directory} (not yet created; parent writable; 0 active leases)",
    )


def _format_leases(leases: Sequence[LiveLease]) -> str:
    noun = "lease" if len(leases) == 1 else "leases"
    if not leases:
        return f"0 active {noun}"
    items = [
        f"{lease.session} (pid {lease.pid})" if lease.pid is not None else lease.session
        for lease in leases
    ]
    return f"{len(leases)} active {noun}: {', '.join(items)}"


# --- Constants ----------------------------------------------------------------

_BASH_HOOK_TIMEOUT = 30
_HOOK_SLOTS: tuple[_HookSlot, ...] = (
    _HookSlot(
        "PreToolUse",
        "ghark-hook-signature",
        "Bash",
        "Bash(gh *)",
        False,
        _BASH_HOOK_TIMEOUT,
    ),
    _HookSlot("SessionStart", "ghark-hook-wake", None, None, True, DEFAULT_TIMEOUT),
    _HookSlot(
        "PostToolUse",
        "ghark-hook-wake",
        "mcp__ghark__pending_events",
        None,
        True,
        DEFAULT_TIMEOUT,
    ),
    _HookSlot(
        "PostToolUse",
        "ghark-hook-subscribe",
        "Bash",
        "Bash(gh *)",
        False,
        _BASH_HOOK_TIMEOUT,
    ),
)
_MANAGED_HOOK_EVENTS = tuple(dict.fromkeys(slot.event for slot in _HOOK_SLOTS))
_GHARK_HOOK_BINARIES = frozenset(slot.binary for slot in _HOOK_SLOTS)
_SLOT_BY_KEY: Mapping[tuple[str, str], _HookSlot] = {
    slot.key: slot for slot in _HOOK_SLOTS
}
_REQUIRED_SLOTS = frozenset(_SLOT_BY_KEY)
_STATUS_LABELS: Mapping[str, str] = {
    "ok": "[OK]  ",
    "warn": "[WARN]",
    "fail": "[FAIL]",
}
