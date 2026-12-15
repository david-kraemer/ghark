"""Command-line interface for ghark setup, diagnostics, and stdio serving."""

from __future__ import annotations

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
            "--project",
            help="Target ./.claude/settings.json instead of ~/.claude/settings.json.",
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
        typer.Option(
            "--dry-run",
            help="Print resulting hook commands without writing settings.json.",
        ),
    ] = False,
) -> None:
    """Idempotently install or update ghark's Claude Code hooks."""
    target = _resolve_settings_option(settings, project)
    assert target is not None
    try:
        updated = install_hooks(target, timeout=timeout, dry_run=dry_run)
    except (ValueError, OSError) as exc:
        typer.echo(f"ghark setup failed: {exc}", err=True)
        raise typer.Exit(code=1) from None
    action = "Would write" if dry_run else "Configured"
    typer.echo(f"{action} ghark hooks in {target}:")
    for event_name, _, command, _ in _iter_ghark_hooks(updated["hooks"]):
        typer.echo(f"  {event_name}: {command}")
    if dry_run:
        typer.echo("Dry run: no files were modified.")


@app.command()
def doctor(
    project: Annotated[
        bool,
        typer.Option(
            "--project",
            help="Inspect ./.claude/settings.json instead of ~/.claude/settings.json.",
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
    """Check GitHub auth, CLI tools, Claude Code hooks, and state directory."""
    target = _resolve_settings_option(settings, project, default_to_user=False)
    checks = run_doctor(settings_path=target, project=project, offline=offline)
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
    """Install or update ghark's 4 Claude Code hook entries in ``settings_path``.

    Preserves all unrelated settings keys and unrelated hook entries. Writes
    atomically unless ``dry_run`` is true.
    """
    if type(timeout) is not int or timeout < 1:
        raise ValueError("Hook timeout must be a positive integer.")
    existing = _load_settings_object(settings_path)
    hooks_section = dict(_validated_hooks_map(existing, settings_path))
    for event_name, new_entries in _desired_hook_entries(bin_dir, timeout).items():
        current = hooks_section.get(event_name, [])
        hooks_section[event_name] = [*_strip_ghark_hooks(current), *new_entries]
    updated = {**existing, "hooks": hooks_section}
    if not dry_run:
        write_text_atomic(settings_path, json.dumps(updated, indent=2) + "\n")
    return updated


def run_doctor(
    *,
    settings_path: pathlib.Path | None = None,
    project: bool = False,
    offline: bool = False,
    state_dir: pathlib.Path | None = None,
    api_probe: Callable[[str, str], str] | None = None,
) -> list[DoctorCheck]:
    """Run all ghark environment and configuration health checks."""
    host_check, host = _check_host()
    token_check, token = _check_token(host)
    return [
        host_check,
        token_check,
        _check_api(host, token, offline=offline, api_probe=api_probe),
        _check_gh_cli(),
        _check_hooks(settings_path=settings_path, project=project),
        _check_state_dir(state_dir),
    ]


# --- Hook settings helpers ----------------------------------------------------


def _resolve_settings_option(
    settings: pathlib.Path | None,
    project: bool,
    *,
    default_to_user: bool = True,
) -> pathlib.Path | None:
    if project and settings is not None:
        typer.echo("Pass either --project or --settings, not both.", err=True)
        raise typer.Exit(code=2)
    if settings is not None:
        return settings.expanduser()
    if not default_to_user:
        return None
    base = pathlib.Path.cwd() if project else pathlib.Path.home()
    return base / ".claude" / "settings.json"


def _load_settings_object(path: pathlib.Path) -> dict[str, Any]:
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
    signature = _hook_executable("ghark-hook-signature", bin_dir)
    subscribe = _hook_executable("ghark-hook-subscribe", bin_dir)
    wake = f"{_hook_executable('ghark-hook-wake', bin_dir)} {timeout}"
    wake_hook = {
        "type": "command",
        "command": wake,
        "asyncRewake": True,
        "timeout": timeout,
    }
    return {
        "PreToolUse": [
            {
                "matcher": "Bash",
                "hooks": [
                    {
                        "type": "command",
                        "if": "Bash(gh *)",
                        "command": signature,
                        "timeout": _BASH_HOOK_TIMEOUT,
                    }
                ],
            }
        ],
        "SessionStart": [{"hooks": [dict(wake_hook)]}],
        "PostToolUse": [
            {"matcher": "mcp__ghark__pending_events", "hooks": [dict(wake_hook)]},
            {
                "matcher": "Bash",
                "hooks": [
                    {
                        "type": "command",
                        "if": "Bash(gh *)",
                        "command": subscribe,
                        "timeout": _BASH_HOOK_TIMEOUT,
                    }
                ],
            },
        ],
    }


def _hook_executable(name: str, bin_dir: pathlib.Path | None) -> str:
    if bin_dir is not None:
        return shlex.quote(str(bin_dir / name))
    sibling = pathlib.Path(sys.executable).parent / name
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return shlex.quote(str(sibling))
    if found := shutil.which(name):
        return shlex.quote(os.path.abspath(found))
    return shlex.quote(str(sibling))


def _strip_ghark_hooks(entries: Sequence[Any]) -> list[Any]:
    kept: list[Any] = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
            kept.append(entry)
            continue
        remaining = [h for h in entry["hooks"] if _parse_ghark_hook(h) is None]
        if remaining:
            kept.append({**entry, "hooks": remaining})
    return kept


def _iter_ghark_hooks(
    hooks: Mapping[str, Any],
) -> Iterator[tuple[str, str, str, bool]]:
    for event_name, entries in hooks.items():
        if not isinstance(entries, list):
            continue
        raw_hooks = (
            hook
            for entry in entries
            if isinstance(entry, dict) and isinstance(entry.get("hooks"), list)
            for hook in entry["hooks"]
        )
        for hook in raw_hooks:
            if (parsed := _parse_ghark_hook(hook)) is not None:
                yield event_name, *parsed


def _parse_ghark_hook(hook: Any) -> tuple[str, str, bool] | None:
    if not isinstance(hook, dict) or not isinstance(
        command := hook.get("command"), str
    ):
        return None
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    legacy_uv = bool(tokens) and pathlib.Path(tokens[0]).name == "uv"
    for token in tokens:
        if (name := pathlib.Path(token).name) in _GHARK_HOOK_BINARIES:
            return name, command, legacy_uv
    return None


# --- Doctor check helpers -----------------------------------------------------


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


def _check_hooks(*, settings_path: pathlib.Path | None, project: bool) -> DoctorCheck:
    paths = _doctor_settings_paths(settings_path, project)
    slots: set[tuple[str, str]] = set()
    legacy = False
    sources: list[pathlib.Path] = []
    for path in paths:
        try:
            file_slots, file_legacy = _inspect_settings_file(path)
        except ValueError as exc:
            return DoctorCheck("hooks", "fail", str(exc))
        if file_slots:
            slots.update(file_slots)
            legacy = legacy or file_legacy
            sources.append(path)
    missing = [
        f"{event}:{binary}"
        for event, binary in _REQUIRED_HOOK_SLOTS
        if (event, binary) not in slots
    ]
    if missing:
        locations = ", ".join(str(p) for p in paths)
        return DoctorCheck(
            "hooks",
            "warn",
            f"Missing hook(s) ({', '.join(missing)}) in {locations}; "
            "run 'ghark setup'.",
        )
    wired_in = ", ".join(str(p) for p in sources)
    if legacy:
        return DoctorCheck(
            "hooks",
            "warn",
            f"All 4 hooks wired in {wired_in}, but using legacy 'uv run'; "
            "run 'ghark setup' to switch to direct scripts.",
        )
    return DoctorCheck("hooks", "ok", f"All 4 ghark hooks wired in {wired_in}.")


def _doctor_settings_paths(
    settings_path: pathlib.Path | None, project: bool
) -> tuple[pathlib.Path, ...]:
    if settings_path is not None:
        return (settings_path,)
    project_path = pathlib.Path.cwd() / ".claude" / "settings.json"
    if project:
        return (project_path,)
    user_path = pathlib.Path.home() / ".claude" / "settings.json"
    if project_path != user_path:
        try:
            include_project = project_path.exists()
        except OSError:
            include_project = True
        if include_project:
            return (user_path, project_path)
    return (user_path,)


def _inspect_settings_file(
    path: pathlib.Path,
) -> tuple[set[tuple[str, str]], bool]:
    data = _load_settings_object(path)
    hooks = _validated_hooks_map(data, path)
    slots: set[tuple[str, str]] = set()
    legacy = False
    for event_name, binary, _, is_legacy in _iter_ghark_hooks(hooks):
        slots.add((event_name, binary))
        legacy = legacy or is_legacy
    return slots, legacy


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
    count = len(leases)
    noun = "lease" if count == 1 else "leases"
    if not leases:
        return f"0 active {noun}"
    items = [
        f"{lease.session} (pid {lease.pid})" if lease.pid is not None else lease.session
        for lease in leases
    ]
    return f"{count} active {noun}: {', '.join(items)}"


_BASH_HOOK_TIMEOUT = 30
_MANAGED_HOOK_EVENTS = ("PreToolUse", "SessionStart", "PostToolUse")
_GHARK_HOOK_BINARIES = frozenset(
    {"ghark-hook-signature", "ghark-hook-subscribe", "ghark-hook-wake"}
)
_REQUIRED_HOOK_SLOTS: tuple[tuple[str, str], ...] = (
    ("PreToolUse", "ghark-hook-signature"),
    ("SessionStart", "ghark-hook-wake"),
    ("PostToolUse", "ghark-hook-wake"),
    ("PostToolUse", "ghark-hook-subscribe"),
)
_STATUS_LABELS: Mapping[str, str] = {
    "ok": "[OK]  ",
    "warn": "[WARN]",
    "fail": "[FAIL]",
}
