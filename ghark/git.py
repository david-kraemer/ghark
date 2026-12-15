"""Local git and gh CLI subprocess helpers."""

import os
import pathlib
import subprocess

import anyio

from .models import DEFAULT_GITHUB_HOST, validate_github_host

__all__ = [
    "gh",
    "gh_auth_token",
    "git",
    "git_branch",
    "git_common_dir",
    "git_remote_urls",
    "github_token",
    "resolve_github_token",
]


def github_token(*, host: str = DEFAULT_GITHUB_HOST) -> str:
    """Read the GitHub token from standard environment variables or ``gh``."""
    return resolve_github_token(host=host)[0]


def resolve_github_token(*, host: str = DEFAULT_GITHUB_HOST) -> tuple[str, str]:
    """Return ``(token, source)`` from standard environment variables or ``gh``."""
    normalized = validate_github_host(host)
    env_vars = (
        ("GH_TOKEN", "GITHUB_TOKEN")
        if normalized == DEFAULT_GITHUB_HOST
        else ("GH_ENTERPRISE_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")
    )
    for var in env_vars:
        if token := os.environ.get(var, "").strip():
            return token, var
    if token := gh_auth_token(host=normalized):
        return token, "gh auth token"
    if normalized == DEFAULT_GITHUB_HOST:
        raise RuntimeError(
            "Set GH_TOKEN or GITHUB_TOKEN, or log in with gh auth login."
        )
    raise RuntimeError(
        "Set GH_ENTERPRISE_TOKEN, GH_TOKEN, or GITHUB_TOKEN, or log in with "
        f"gh auth login --hostname {normalized}."
    )


async def git_branch(directory: pathlib.Path) -> str:
    """The checked-out branch; empty when HEAD is detached."""
    return (await git(directory, "branch", "--show-current")).strip()


async def git_remote_urls(directory: pathlib.Path) -> tuple[str, ...]:
    """The fetch and push URLs of every remote, each once, in git's order."""
    lines = (await git(directory, "remote", "-v")).splitlines()
    return tuple(dict.fromkeys(line.split()[1] for line in lines if line.strip()))


async def git_common_dir(directory: pathlib.Path) -> pathlib.Path:
    """The shared ``.git`` directory of a checkout or linked worktree."""
    output = (await git(directory, "rev-parse", "--git-common-dir")).strip()
    if not output:
        raise RuntimeError(f"git rev-parse returned empty common dir in {directory}")
    raw = pathlib.Path(output)
    return (raw if raw.is_absolute() else directory / raw).resolve()


async def git(directory: pathlib.Path, *args: str) -> str:
    """Run git in ``directory`` and return its stdout; raise if git fails."""
    # stdin is the MCP transport; the child must not inherit it.
    with anyio.fail_after(_GIT_TIMEOUT_SECONDS):
        result = await anyio.run_process(
            ["git", "-C", str(directory), *args],
            stdin=subprocess.DEVNULL,
            check=False,
        )
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip()
        raise RuntimeError(f"git {args[0]} failed in {directory}: {detail}")
    return result.stdout.decode(errors="replace")


def gh_auth_token(*, host: str = DEFAULT_GITHUB_HOST) -> str:
    """Read the active ``gh`` CLI auth token, or empty string if unavailable."""
    normalized = validate_github_host(host)
    if normalized == DEFAULT_GITHUB_HOST and not os.environ.get("GH_HOST", "").strip():
        return gh("auth", "token")
    return gh("auth", "token", "--hostname", normalized)


def gh(*args: str) -> str:
    """Run the ``gh`` CLI with a timeout and return stripped stdout on success."""
    # stdin is the MCP transport; the child must not inherit it.
    try:
        result = subprocess.run(
            ["gh", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_GH_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


_GH_TIMEOUT_SECONDS = 10
_GIT_TIMEOUT_SECONDS = 10
