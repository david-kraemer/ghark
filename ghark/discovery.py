"""Find the open pull requests that a session without saved state most plausibly owns.

When no persisted state file exists yet, the project's git checkout (including
a linked worktree) identifies what the session is working on: a pull request is
claimed when the token's owner authored it, its repository is one of the
checkout's GitHub remotes, and its head branch is the branch checked out there.
Matching every local branch instead would hand each session in a busy
repository every open PR, stale ones included, and each review comment would
wake all of them.
"""

import dataclasses
import functools
import pathlib
import re
from collections.abc import Sequence
from typing import Protocol

from .git import git_branch, git_common_dir, git_remote_urls
from .models import (
    DEFAULT_GITHUB_HOST,
    AuthoredPullRequest,
    PullRequestRef,
    validate_github_host,
)

__all__ = [
    "LocalCheckout",
    "github_repository",
    "local_checkout",
    "owned_pull_requests",
    "resolve_checkout_dir",
]


class _PullRequestClient(Protocol):
    async def viewer_pull_requests(self) -> tuple[AuthoredPullRequest, ...]: ...


@dataclasses.dataclass(frozen=True, slots=True)
class LocalCheckout:
    """The GitHub repositories a checkout's remotes name, and its branch."""

    #: Lowercase ``owner/repo`` names.
    repositories: frozenset[str]
    #: Empty when HEAD is detached.
    branch: str

    def owns(self, authored: AuthoredPullRequest) -> bool:
        pr = authored.pr
        return (
            f"{pr.owner}/{pr.repo}".lower() in self.repositories
            and authored.head_branch == self.branch
        )


async def owned_pull_requests(
    directory: pathlib.Path,
    github: _PullRequestClient,
    *,
    working_dir: pathlib.Path | Sequence[pathlib.Path | None] | None = None,
    host: str = DEFAULT_GITHUB_HOST,
) -> tuple[PullRequestRef, ...]:
    """Open PRs by the viewer from the checked-out branch of a local remote.

    When ``working_dir`` belongs to the same git repository as ``directory``
    (such as a linked worktree), inspects ``working_dir``'s checked-out branch
    instead of ``directory``'s.

    Raises when the resolved checkout is not a git checkout or GitHub cannot be
    read; the caller decides how to fail.
    """
    normalized_host = validate_github_host(host)
    checkout_dir = await resolve_checkout_dir(directory, working_dir)
    checkout = await local_checkout(checkout_dir, host=normalized_host)
    if not checkout.repositories or not checkout.branch:
        return ()
    authored = await github.viewer_pull_requests()
    owned = {pr.pr for pr in authored if checkout.owns(pr)}
    return tuple(sorted(owned, key=lambda pr: pr.sort_key))


async def resolve_checkout_dir(
    project_dir: pathlib.Path,
    working_dirs: pathlib.Path | Sequence[pathlib.Path | None] | None = None,
) -> pathlib.Path:
    """Prefer the first candidate sharing ``project_dir``'s git repository.

    Claude Code sessions started in a linked git worktree (such as
    ``.claude/worktrees/*``) keep ``CLAUDE_PROJECT_DIR`` pointing at the main
    checkout while ``PWD`` or the process working directory points into the
    worktree. Comparing ``git rev-parse --git-common-dir`` selects the
    worktree's branch without letting an unrelated directory (for example the
    ``ghark`` checkout under ``uv run --directory``) hijack discovery.
    """
    candidates = _candidate_dirs(project_dir, working_dirs)
    if not candidates:
        return project_dir
    try:
        project_common = await git_common_dir(project_dir)
    except (RuntimeError, TimeoutError, OSError):
        return project_dir
    for candidate in candidates:
        try:
            if await git_common_dir(candidate) == project_common:
                return candidate
        except (RuntimeError, TimeoutError, OSError):
            continue
    return project_dir


async def local_checkout(
    directory: pathlib.Path, *, host: str = DEFAULT_GITHUB_HOST
) -> LocalCheckout:
    """Read the GitHub remotes and checked-out branch of a git checkout."""
    normalized_host = validate_github_host(host)
    urls = await git_remote_urls(directory)
    repos = frozenset(
        repo
        for url in urls
        if (repo := github_repository(url, host=normalized_host)) is not None
    )
    return LocalCheckout(repositories=repos, branch=await git_branch(directory))


def github_repository(url: str, *, host: str = DEFAULT_GITHUB_HOST) -> str | None:
    """The lowercase ``owner/repo`` of a GitHub remote URL on ``host``, else None."""
    normalized_host = validate_github_host(host)
    match = _remote_pattern(normalized_host).search(url.strip())
    return f"{match['owner']}/{match['repo']}".lower() if match else None


def _candidate_dirs(
    project_dir: pathlib.Path,
    working_dirs: pathlib.Path | Sequence[pathlib.Path | None] | None,
) -> tuple[pathlib.Path, ...]:
    if working_dirs is None:
        return ()
    raw: Sequence[pathlib.Path | None] = (
        (working_dirs,) if isinstance(working_dirs, pathlib.Path) else working_dirs
    )
    try:
        resolved_project = project_dir.resolve()
    except OSError:
        return ()
    candidates: list[pathlib.Path] = []
    for candidate in raw:
        if candidate is None:
            continue
        try:
            if candidate.is_dir() and candidate.resolve() != resolved_project:
                candidates.append(candidate)
        except OSError:
            continue
    return tuple(candidates)


# git@<host>:o/r.git, ssh://git@<host>[:port]/o/r, https://<host>[:port]/o/r.git
@functools.lru_cache(maxsize=16)
def _remote_pattern(host: str) -> re.Pattern[str]:
    escaped = re.escape(host)
    return re.compile(
        rf"^(?:[A-Za-z][A-Za-z0-9+.-]*://(?:[^/?#@\s]+@)?(?i:{escaped})(?::[1-9][0-9]*)?/"
        rf"|(?:[^/?#@:\s]+@)?(?i:{escaped}):)"
        r"(?P<owner>[A-Za-z0-9_-]+)/(?P<repo>[A-Za-z0-9._-]+?)(?:\.git)?/?$"
    )
