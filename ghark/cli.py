"""Command-line interface for ghark setup, diagnostics, and stdio serving."""

import dataclasses
import json
import math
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
    try:
        target = _resolve_setup_target(
            project=project, settings=settings, cwd=pathlib.Path.cwd()
        )
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from None
    try:
        updated = install_hooks(target, timeout=timeout, dry_run=dry_run)
    except (ValueError, OSError) as exc:
        typer.echo(f"ghark setup failed: {exc}", err=True)
        raise typer.Exit(code=1) from None
    action = "Would write" if dry_run else "Configured"
    typer.echo(f"{action} ghark hooks in {target}:")
    for hook in _iter_ghark_hooks(updated["hooks"]):
        typer.echo(f"  {hook.event}: {hook.command}")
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
    """Install or update ghark's 4 Claude Code hook entries in ``settings_path``.

    Preserves all unrelated settings keys and unrelated hook entries. Writes
    atomically unless ``dry_run`` is true.
    """
    if type(timeout) is not int or timeout < 1:
        raise ValueError("Hook timeout must be a positive integer.")
    existing = _load_settings_object(settings_path)
    hooks_section = dict(_validated_hooks_map(existing, settings_path))
    _clean_unmanaged_hooks(hooks_section)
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
    targets = _resolve_doctor_targets(
        project=project, settings=settings_path, cwd=pathlib.Path.cwd()
    )
    host_check, host = _check_host()
    token_check, token = _check_token(host)
    return [
        host_check,
        token_check,
        _check_api(host, token, offline=offline, api_probe=api_probe),
        _check_gh_cli(),
        _check_hooks(targets),
        _check_state_dir(state_dir),
    ]


# --- Hook settings helpers ----------------------------------------------------


def _resolve_setup_target(
    *,
    project: bool,
    settings: pathlib.Path | None,
    cwd: pathlib.Path,
) -> pathlib.Path:
    if project and settings is not None:
        raise ValueError("Pass either --project or --settings, not both.")
    if settings is not None:
        return settings.expanduser()
    base = cwd if project else pathlib.Path.home()
    return base / ".claude" / "settings.json"


def _resolve_doctor_targets(
    *,
    project: bool,
    settings: pathlib.Path | None,
    cwd: pathlib.Path,
) -> tuple[pathlib.Path, ...]:
    if project and settings is not None:
        raise ValueError("Pass either --project or --settings, not both.")
    if settings is not None:
        return (settings.expanduser(),)
    project_path = cwd / ".claude" / "settings.json"
    if project:
        return (project_path,)
    user_path = pathlib.Path.home() / ".claude" / "settings.json"
    if project_path != user_path and _path_exists_or_unreadable(project_path):
        return (user_path, project_path)
    return (user_path,)


def _path_exists_or_unreadable(path: pathlib.Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return True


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
    entries: dict[str, list[dict[str, Any]]] = {
        event: [] for event in _MANAGED_HOOK_EVENTS
    }
    for spec in _HOOK_SLOT_SPECS:
        entries[spec.event].append(_hook_group(spec, bin_dir, timeout))
    return entries


def _hook_group(
    spec: _HookSlotSpec, bin_dir: pathlib.Path | None, wake_timeout: int
) -> dict[str, Any]:
    group: dict[str, Any] = {}
    if spec.matcher is not None:
        group["matcher"] = spec.matcher
    group["hooks"] = [_command_hook(spec, bin_dir, wake_timeout)]
    return group


def _command_hook(
    spec: _HookSlotSpec, bin_dir: pathlib.Path | None, wake_timeout: int
) -> dict[str, Any]:
    timeout = wake_timeout if spec.async_rewake else spec.timeout
    executable = _hook_executable(spec.binary, bin_dir)
    command = f"{executable} {timeout}" if spec.async_rewake else executable
    hook: dict[str, Any] = {"type": "command"}
    if spec.if_filter is not None:
        hook["if"] = spec.if_filter
    hook["command"] = command
    if spec.async_rewake:
        hook["asyncRewake"] = True
    hook["timeout"] = timeout
    return hook


def _hook_executable(name: str, bin_dir: pathlib.Path | None) -> str:
    if bin_dir is not None:
        return shlex.quote(str(bin_dir / name))
    sibling = pathlib.Path(sys.executable).parent / name
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return shlex.quote(str(sibling))
    if found := shutil.which(name):
        return shlex.quote(os.path.normpath(pathlib.Path(found).absolute()))
    return shlex.quote(str(sibling))


def _clean_unmanaged_hooks(hooks_section: dict[str, Any]) -> None:
    for event_name in list(hooks_section):
        if event_name in _MANAGED_HOOK_EVENTS:
            continue
        entries = hooks_section[event_name]
        if not isinstance(entries, list):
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
        if isinstance(entries, list):
            yield from _iter_event_hooks(event_name, entries)


def _iter_event_hooks(event_name: str, entries: Sequence[Any]) -> Iterator[_ParsedHook]:
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(
            raw_hooks := entry.get("hooks"), list
        ):
            continue
        matcher = entry.get("matcher")
        parsed_hooks = (
            _parse_ghark_hook(hook, event=event_name, matcher=matcher)
            for hook in raw_hooks
        )
        yield from (parsed for parsed in parsed_hooks if parsed is not None)


def _parse_ghark_hook(
    hook: Any, *, event: str = "", matcher: Any = None
) -> _ParsedHook | None:
    if not isinstance(hook, dict):
        return None
    command = hook.get("command")
    if not isinstance(command, str):
        return None
    quote_error: str | None = None
    try:
        tokens = shlex.split(command)
    except ValueError as exc:
        quote_error = str(exc)
        tokens = command.split()
    cmd_tokens = _command_tokens(tokens)
    if not cmd_tokens:
        return None
    binary_idx = next(
        (
            idx
            for idx, token in enumerate(cmd_tokens)
            if not _is_env_assignment(token)
            and pathlib.Path(token).name in _GHARK_HOOK_BINARIES
        ),
        None,
    )
    if binary_idx is None:
        return None
    binary = pathlib.Path(cmd_tokens[binary_idx]).name
    target = cmd_tokens[0]
    return _ParsedHook(
        event=event,
        binary=binary,
        command=command,
        target=target,
        legacy_uv=pathlib.Path(target).name == "uv",
        matcher=matcher,
        async_rewake=hook.get("asyncRewake") is True,
        hook_type=hook.get("type"),
        quote_error=quote_error,
        cli_args=cmd_tokens[binary_idx + 1 :],
        has_json_timeout="timeout" in hook,
        json_timeout=hook.get("timeout"),
    )


def _command_tokens(tokens: Sequence[str]) -> tuple[str, ...]:
    i = _skip_env_assignments(tokens, 0)
    while i < len(tokens) and _is_unwrappable_env(tokens[i]):
        i = _skip_env_wrapper(tokens, i + 1)
    return tuple(tokens[i:])


def _is_env_assignment(token: str) -> bool:
    name, sep, _ = token.partition("=")
    return bool(sep) and name.isidentifier()


def _skip_env_assignments(tokens: Sequence[str], i: int) -> int:
    while i < len(tokens) and _is_env_assignment(tokens[i]):
        i += 1
    return i


def _is_unwrappable_env(token: str) -> bool:
    if token == "env":
        return True
    return pathlib.Path(token).name == "env" and _is_executable_target(token)


def _skip_env_wrapper(tokens: Sequence[str], i: int) -> int:
    while i < len(tokens):
        token = tokens[i]
        if token == "--":
            return _skip_env_assignments(tokens, i + 1)
        if token in _ENV_VALUE_FLAGS:
            i += 2
            continue
        if token.startswith("-") and token != "-":
            i += 1
            continue
        if _is_env_assignment(token):
            i += 1
            continue
        break
    return i


# --- Doctor check helpers -----------------------------------------------------


def _check_host() -> tuple[DoctorCheck, str | None]:
    try:
        host = ghark_host()
    except ValueError as exc:
        return DoctorCheck("github_host", "fail", str(exc)), None
    return DoctorCheck("github_host", "ok", host), host


def _check_token(host: str | None) -> tuple[DoctorCheck, str | None]:
    if host is None:
        check = DoctorCheck(
            "github_token", "fail", "Skipped because GitHub host is invalid."
        )
        return check, None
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
    reports: list[_FileHookReport] = []
    for path in targets:
        try:
            reports.append(_inspect_settings_file(path))
        except ValueError as exc:
            return DoctorCheck("hooks", "fail", str(exc))
    issues = [issue for report in reports for issue in report.issues]
    if issues:
        return DoctorCheck("hooks", "fail", f"{'; '.join(issues)}; run 'ghark setup'.")
    complete = [report for report in reports if report.is_complete]
    if not complete:
        return DoctorCheck("hooks", "warn", _missing_hooks_detail(reports))
    legacy_files = [report for report in reports if report.legacy_uv]
    if legacy_files:
        return DoctorCheck(
            "hooks", "warn", _legacy_hooks_detail(complete, legacy_files)
        )
    wired_in = ", ".join(str(report.path) for report in complete)
    return DoctorCheck("hooks", "ok", f"All 4 ghark hooks wired in {wired_in}.")


def _legacy_hooks_detail(
    complete: Sequence[_FileHookReport], legacy_files: Sequence[_FileHookReport]
) -> str:
    wired_in = ", ".join(str(report.path) for report in complete)
    if legacy_files == complete:
        return (
            f"All 4 hooks wired in {wired_in}, but using legacy 'uv run'; "
            "run 'ghark setup' to switch to direct scripts."
        )
    legacy_in = ", ".join(str(report.path) for report in legacy_files)
    return (
        f"All 4 hooks wired in {wired_in}, but legacy 'uv run' hooks "
        f"found in {legacy_in}; run 'ghark setup' to switch to direct scripts."
    )


def _inspect_settings_file(path: pathlib.Path) -> _FileHookReport:
    data = _load_settings_object(path)
    hooks = _validated_hooks_map(data, path)
    valid_slots: set[tuple[str, str]] = set()
    issues: list[str] = []
    legacy_uv = False
    for parsed in _iter_ghark_hooks(hooks):
        legacy_uv = legacy_uv or parsed.legacy_uv
        entry_issues = _validate_ghark_hook(parsed, path)
        if entry_issues:
            issues.extend(entry_issues)
        else:
            valid_slots.add(parsed.slot_key)
    return _FileHookReport(
        path=path,
        valid_slots=frozenset(valid_slots),
        issues=tuple(issues),
        legacy_uv=legacy_uv,
    )


def _validate_ghark_hook(parsed: _ParsedHook, path: pathlib.Path) -> list[str]:
    spec = _SPEC_BY_SLOT.get(parsed.slot_key)
    if spec is None:
        return [f"{path}: unexpected hook slot {parsed.slot_id}"]
    issues: list[str] = []
    if parsed.hook_type != "command":
        issues.append(
            f"{path}: {spec.slot_id} has type {parsed.hook_type!r} (expected 'command')"
        )
    if parsed.quote_error is not None:
        issues.append(
            f"{path}: {spec.slot_id} has invalid shell quoting ({parsed.quote_error})"
        )
    if not _is_executable_target(parsed.target):
        issues.append(
            f"{path}: {spec.slot_id} target is missing or not executable "
            f"({parsed.target})"
        )
    if spec.async_rewake and not parsed.async_rewake:
        issues.append(f"{path}: {spec.slot_id} is missing asyncRewake: true")
    if not spec.matches_group(parsed.matcher):
        issues.append(
            f"{path}: {spec.slot_id} {_matcher_mismatch(spec, parsed.matcher)}"
        )
    if spec.async_rewake and parsed.quote_error is None:
        issues.extend(_wake_timeout_issues(parsed, spec, path))
    return issues


def _wake_timeout_issues(
    parsed: _ParsedHook, spec: _HookSlotSpec, path: pathlib.Path
) -> list[str]:
    issues: list[str] = []
    cli_timeout: float | None = DEFAULT_TIMEOUT
    if parsed.cli_args:
        cli_timeout = _parse_positive_timeout(parsed.cli_args[0])
        if cli_timeout is None:
            issues.append(
                f"{path}: {spec.slot_id} has invalid CLI timeout {parsed.cli_args[0]!r}"
            )
    if not parsed.has_json_timeout:
        return issues
    json_timeout = _valid_json_timeout(parsed.json_timeout)
    if json_timeout is None:
        issues.append(
            f"{path}: {spec.slot_id} has invalid timeout {parsed.json_timeout!r}"
        )
        return issues
    if cli_timeout is not None and cli_timeout != json_timeout:
        issues.append(
            f"{path}: {spec.slot_id} CLI timeout ({cli_timeout:g}s) does not "
            f"match hook timeout ({json_timeout:g}s)"
        )
    return issues


def _parse_positive_timeout(raw: str) -> float | None:
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if math.isfinite(value) and value > 0 else None


def _valid_json_timeout(raw: Any) -> float | None:
    if type(raw) not in (int, float):
        return None
    value = float(raw)
    return value if math.isfinite(value) and value > 0 else None


def _matcher_mismatch(spec: _HookSlotSpec, actual: Any) -> str:
    if spec.matcher is None:
        return f"has matcher {actual!r} (expected omitted or '*')"
    if actual is None:
        return f"is missing matcher (expected {spec.matcher!r})"
    return f"has matcher {actual!r} (expected {spec.matcher!r})"


def _is_executable_target(target: str) -> bool:
    if not target:
        return False
    has_sep = os.sep in target or (os.altsep is not None and os.altsep in target)
    if has_sep:
        try:
            path = pathlib.Path(target).expanduser()
            return path.is_file() and os.access(path, os.X_OK)
        except OSError, RuntimeError:
            return False
    return shutil.which(target) is not None


def _missing_hooks_detail(reports: Sequence[_FileHookReport]) -> str:
    if len(reports) == 1:
        report = reports[0]
        missing = ", ".join(report.missing_slots)
        return f"Missing hook(s) ({missing}) in {report.path}; run 'ghark setup'."
    if not any(report.valid_slots for report in reports):
        locations = ", ".join(str(report.path) for report in reports)
        missing = ", ".join(spec.slot_id for spec in _HOOK_SLOT_SPECS)
        return f"Missing hook(s) ({missing}) in {locations}; run 'ghark setup'."
    per_file = "; ".join(
        f"{report.path} missing {', '.join(report.missing_slots)}" for report in reports
    )
    return (
        "Incomplete hook wiring (no single settings file has all 4 hooks): "
        f"{per_file}; run 'ghark setup'."
    )


def _check_state_dir(state_dir: pathlib.Path | None) -> DoctorCheck:
    directory = ghark_state_dir() if state_dir is None else state_dir
    try:
        return _inspect_state_dir(directory)
    except OSError as exc:
        return DoctorCheck("state_dir", "fail", f"Could not access {directory}: {exc}")


def _inspect_state_dir(directory: pathlib.Path) -> DoctorCheck:
    if directory.exists():
        if not directory.is_dir():
            detail = f"{directory} exists but is not a directory."
            return DoctorCheck("state_dir", "fail", detail)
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


# --- Internal hook specs & constants ------------------------------------------


@dataclasses.dataclass(frozen=True, slots=True)
class _HookSlotSpec:
    event: str
    binary: str
    matcher: str | None = None
    if_filter: str | None = None
    async_rewake: bool = False
    timeout: int = DEFAULT_TIMEOUT

    @property
    def slot_key(self) -> tuple[str, str]:
        return (self.event, self.binary)

    @property
    def slot_id(self) -> str:
        return f"{self.event}:{self.binary}"

    def matches_group(self, matcher: Any) -> bool:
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
    quote_error: str | None = None
    cli_args: tuple[str, ...] = ()
    has_json_timeout: bool = False
    json_timeout: Any = None

    @property
    def slot_key(self) -> tuple[str, str]:
        return (self.event, self.binary)

    @property
    def slot_id(self) -> str:
        return f"{self.event}:{self.binary}"


@dataclasses.dataclass(frozen=True, slots=True)
class _FileHookReport:
    path: pathlib.Path
    valid_slots: frozenset[tuple[str, str]]
    issues: tuple[str, ...]
    legacy_uv: bool

    @property
    def is_complete(self) -> bool:
        return not self.issues and self.valid_slots >= _REQUIRED_SLOT_KEYS

    @property
    def missing_slots(self) -> tuple[str, ...]:
        return tuple(
            spec.slot_id
            for spec in _HOOK_SLOT_SPECS
            if spec.slot_key not in self.valid_slots
        )


_BASH_HOOK_TIMEOUT = 30
_ENV_VALUE_FLAGS = frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"})
_HOOK_SLOT_SPECS: tuple[_HookSlotSpec, ...] = (
    _HookSlotSpec(
        event="PreToolUse",
        binary="ghark-hook-signature",
        matcher="Bash",
        if_filter="Bash(gh *)",
        timeout=_BASH_HOOK_TIMEOUT,
    ),
    _HookSlotSpec(
        event="SessionStart",
        binary="ghark-hook-wake",
        async_rewake=True,
        timeout=DEFAULT_TIMEOUT,
    ),
    _HookSlotSpec(
        event="PostToolUse",
        binary="ghark-hook-wake",
        matcher="mcp__ghark__pending_events",
        async_rewake=True,
        timeout=DEFAULT_TIMEOUT,
    ),
    _HookSlotSpec(
        event="PostToolUse",
        binary="ghark-hook-subscribe",
        matcher="Bash",
        if_filter="Bash(gh *)",
        timeout=_BASH_HOOK_TIMEOUT,
    ),
)
_MANAGED_HOOK_EVENTS = tuple(dict.fromkeys(spec.event for spec in _HOOK_SLOT_SPECS))
_GHARK_HOOK_BINARIES = frozenset(spec.binary for spec in _HOOK_SLOT_SPECS)
_SPEC_BY_SLOT: Mapping[tuple[str, str], _HookSlotSpec] = {
    spec.slot_key: spec for spec in _HOOK_SLOT_SPECS
}
_REQUIRED_SLOT_KEYS = frozenset(_SPEC_BY_SLOT)
_STATUS_LABELS: Mapping[str, str] = {
    "ok": "[OK]  ",
    "warn": "[WARN]",
    "fail": "[FAIL]",
}
