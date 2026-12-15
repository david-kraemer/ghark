"""Tests for startup git/worktree discovery and environment configuration."""

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

import anyio
import httpx
from _helpers import (
    _discovery_responder,
    _git,
    _mock_client,
)

import ghark.channel
import ghark.config
import ghark.discovery
import ghark.gh
import ghark.models
import ghark.server
import ghark.session


class DiscoveryConfigTests(unittest.TestCase):
    def test_discover_is_on_unless_disabled(self) -> None:
        for value, expected in [("", True), ("1", True), ("0", False), ("Off", False)]:
            with unittest.mock.patch.dict(os.environ, {"GHARK_DISCOVER": value}):
                self.assertIs(ghark.config.ghark_discover(), expected, value)

    def test_invalid_interval_env_vars_fall_back_to_defaults(self) -> None:
        for bad in ("", "soon", "nan", "inf"):
            with (
                self.subTest(value=bad),
                unittest.mock.patch.dict(
                    os.environ,
                    {"GHARK_POLL_SECONDS": bad, "GHARK_BATCH_SECONDS": bad},
                ),
            ):
                self.assertEqual(ghark.config.ghark_poll_seconds(), 30)
                self.assertEqual(ghark.config.ghark_batch_seconds(), 5)

    def test_project_dir_prefers_claude_then_pwd(self) -> None:
        env = {"CLAUDE_PROJECT_DIR": "/claude", "PWD": "/pwd"}
        with unittest.mock.patch.dict(os.environ, env):
            self.assertEqual(ghark.config.ghark_project_dir(), pathlib.Path("/claude"))
            del os.environ["CLAUDE_PROJECT_DIR"]
            self.assertEqual(ghark.config.ghark_project_dir(), pathlib.Path("/pwd"))
            del os.environ["PWD"]
            self.assertEqual(ghark.config.ghark_project_dir(), pathlib.Path.cwd())

    def test_working_dir_reads_pwd_or_none(self) -> None:
        with unittest.mock.patch.dict(
            os.environ, {"GH_TOKEN": "tok", "PWD": "/worktree"}
        ):
            self.assertEqual(
                ghark.config.ghark_working_dir(), pathlib.Path("/worktree")
            )
            self.assertEqual(
                ghark.config.settings_from_env().working_dir,
                pathlib.Path("/worktree"),
            )
            os.environ["PWD"] = ""
            self.assertIsNone(ghark.config.ghark_working_dir())
            del os.environ["PWD"]
            self.assertIsNone(ghark.config.ghark_working_dir())
            self.assertIsNone(ghark.config.settings_from_env().working_dir)

    def test_github_repository_from_remote_urls(self) -> None:
        repository = ghark.discovery.github_repository
        self.assertEqual(repository("git@github.com:Owner/repo.git"), "owner/repo")
        self.assertEqual(repository("https://github.com/owner/re.po"), "owner/re.po")
        self.assertEqual(repository("ssh://git@github.com/owner/repo/"), "owner/repo")
        self.assertIsNone(repository("https://gitlab.com/owner/repo.git"))


class DiscoveryTests(unittest.IsolatedAsyncioTestCase):
    """Discover PRs from a real git checkout and a mocked GitHub."""

    AUTHORED = (
        ("owner", "repo", 1, "feature-a"),  # Checked out, origin remote.
        ("owner", "repo", 2, "gone"),  # No local branch.
        ("other", "repo", 3, "feature-a"),  # Not a remote of the checkout.
        ("upstream", "repo", 4, "feature-a"),  # Checked out, upstream remote.
        ("owner", "repo", 5, "feature-b"),  # Local but not checked out.
    )

    def setUp(self) -> None:
        self.repo = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        _git(self.repo, "init", "--quiet", "--initial-branch=main")
        _git(self.repo, "commit", "--quiet", "--allow-empty", "-m", "init")
        _git(self.repo, "branch", "feature-a")
        _git(self.repo, "branch", "feature-b")
        _git(self.repo, "checkout", "--quiet", "feature-a")
        _git(self.repo, "remote", "add", "origin", "git@github.com:owner/repo.git")
        _git(self.repo, "remote", "add", "upstream", "https://github.com/Upstream/repo")
        _git(self.repo, "remote", "add", "mirror", "https://gitlab.com/owner/repo")

    async def test_owned_pull_requests_match_remote_and_branch(self) -> None:
        github = await _mock_client(
            _discovery_responder(
                [
                    ("owner", "repo", 10, "feature-a"),
                    *self.AUTHORED,
                ]
            )
        )
        self.addAsyncCleanup(github.close)

        owned = await ghark.discovery.owned_pull_requests(self.repo, github)

        self.assertEqual(
            [str(pr) for pr in owned],
            ["owner/repo#1", "owner/repo#10", "upstream/repo#4"],
        )

    async def test_linked_worktree_working_dir_overrides_project_branch(self) -> None:
        worktree = self.repo / ".claude" / "worktrees" / "wt-b"
        _git(self.repo, "worktree", "add", "--quiet", str(worktree), "feature-b")
        subdir = worktree / "nested"
        subdir.mkdir()

        sibling_tmp = self.enterContext(tempfile.TemporaryDirectory())
        sibling = pathlib.Path(sibling_tmp) / "sibling-wt"
        _git(
            self.repo,
            "worktree",
            "add",
            "--quiet",
            str(sibling),
            "-b",
            "feature-c",
        )

        github = await _mock_client(
            _discovery_responder([*self.AUTHORED, ("owner", "repo", 6, "feature-c")])
        )
        self.addAsyncCleanup(github.close)

        self.assertEqual(
            await ghark.discovery.resolve_checkout_dir(self.repo, worktree),
            worktree,
        )
        self.assertEqual(
            await ghark.discovery.resolve_checkout_dir(self.repo, subdir),
            subdir,
        )
        self.assertEqual(
            await ghark.discovery.resolve_checkout_dir(self.repo, sibling),
            sibling,
        )

        owned = await ghark.discovery.owned_pull_requests(
            self.repo, github, working_dir=worktree
        )
        self.assertEqual([str(pr) for pr in owned], ["owner/repo#5"])

        owned_subdir = await ghark.discovery.owned_pull_requests(
            self.repo, github, working_dir=subdir
        )
        self.assertEqual([str(pr) for pr in owned_subdir], ["owner/repo#5"])

        owned_sibling = await ghark.discovery.owned_pull_requests(
            self.repo, github, working_dir=sibling
        )
        self.assertEqual([str(pr) for pr in owned_sibling], ["owner/repo#6"])

        state = ghark.session.SessionState()
        with self.assertLogs("ghark", "INFO") as logs:
            await ghark.server.SessionService(state, github).discover(
                self.repo, working_dir=worktree
            )
        self.assertEqual(
            [str(watch.pr) for watch in state.subscriptions()],
            ["owner/repo#5"],
        )
        self.assertTrue(
            any(str(worktree) in line for line in logs.output),
            logs.output,
        )

    async def test_unrelated_git_repo_working_dir_does_not_hijack_discovery(
        self,
    ) -> None:
        other_repo = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        _git(other_repo, "init", "--quiet", "--initial-branch=feature-b")
        _git(other_repo, "commit", "--quiet", "--allow-empty", "-m", "other")
        _git(other_repo, "remote", "add", "origin", "git@github.com:owner/repo.git")

        github = await _mock_client(_discovery_responder(self.AUTHORED))
        self.addAsyncCleanup(github.close)

        resolved = await ghark.discovery.resolve_checkout_dir(self.repo, other_repo)
        self.assertEqual(resolved, self.repo)

        owned = await ghark.discovery.owned_pull_requests(
            self.repo, github, working_dir=other_repo
        )
        self.assertEqual([str(pr) for pr in owned], ["owner/repo#1", "upstream/repo#4"])

    async def test_non_git_and_missing_working_dir_fall_back_to_project_dir(
        self,
    ) -> None:
        non_git = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        missing = non_git / "does-not-exist"
        regular_file = non_git / "note.txt"
        regular_file.write_text("hello")

        github = await _mock_client(_discovery_responder(self.AUTHORED))
        self.addAsyncCleanup(github.close)

        for candidate in (None, non_git, missing, regular_file):
            with self.subTest(working_dir=candidate):
                self.assertEqual(
                    await ghark.discovery.resolve_checkout_dir(self.repo, candidate),
                    self.repo,
                )
                owned = await ghark.discovery.owned_pull_requests(
                    self.repo, github, working_dir=candidate
                )
                self.assertEqual(
                    [str(pr) for pr in owned],
                    ["owner/repo#1", "upstream/repo#4"],
                )

    async def test_resolve_checkout_dir_falls_back_to_cwd_and_survives_git_errors(
        self,
    ) -> None:
        worktree = self.repo / ".claude" / "worktrees" / "wt-cwd"
        _git(self.repo, "worktree", "add", "--quiet", str(worktree), "feature-b")

        other_repo = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        _git(other_repo, "init", "--quiet", "--initial-branch=feature-b")
        _git(other_repo, "commit", "--quiet", "--allow-empty", "-m", "other")

        # When PWD is unset or equals project_dir, falls back to the second candidate.
        self.assertEqual(
            await ghark.discovery.resolve_checkout_dir(self.repo, (None, worktree)),
            worktree,
        )
        self.assertEqual(
            await ghark.discovery.resolve_checkout_dir(
                self.repo, (self.repo, worktree)
            ),
            worktree,
        )
        # Unrelated candidate (e.g. Path.cwd() in another repo) is rejected.
        self.assertEqual(
            await ghark.discovery.resolve_checkout_dir(self.repo, (None, other_repo)),
            self.repo,
        )
        # TimeoutError and FileNotFoundError degrade cleanly to project_dir.
        for exc in (TimeoutError("git timed out"), FileNotFoundError("git")):
            with (
                self.subTest(exc=type(exc).__name__),
                unittest.mock.patch("ghark.discovery.git_common_dir", side_effect=exc),
            ):
                self.assertEqual(
                    await ghark.discovery.resolve_checkout_dir(self.repo, worktree),
                    self.repo,
                )
        # Error on first candidate still tries subsequent valid candidate.
        real_git_common_dir = ghark.discovery.git_common_dir

        async def flaky_common_dir(directory: pathlib.Path) -> pathlib.Path:
            if directory == other_repo:
                raise TimeoutError("timed out")
            return await real_git_common_dir(directory)

        with unittest.mock.patch(
            "ghark.discovery.git_common_dir", side_effect=flaky_common_dir
        ):
            self.assertEqual(
                await ghark.discovery.resolve_checkout_dir(
                    self.repo, (other_repo, worktree)
                ),
                worktree,
            )

        # create_server() discovery uses Path.cwd() fallback when PWD is unset.
        github = await _mock_client(_discovery_responder(self.AUTHORED))
        self.addAsyncCleanup(github.close)
        state = ghark.session.SessionState()
        with unittest.mock.patch.object(pathlib.Path, "cwd", return_value=worktree):
            server = ghark.server.create_server(
                state=state,
                github=github,
                channel=ghark.channel.ClaudeChannel(),
                settings=ghark.config.Settings(
                    github_token="test-token",
                    poll_interval=3600,
                    discover=True,
                    project_dir=self.repo,
                    working_dir=None,
                ),
                claude_session=None,
            )
            async with server.lifespan(server):
                for _ in range(100):
                    if state.subscriptions():
                        break
                    await anyio.sleep(0.01)
        self.assertEqual(
            [str(watch.pr) for watch in state.subscriptions()],
            ["owner/repo#5"],
        )

    async def test_discover_subscribes_with_baseline(self) -> None:
        requests: list[str] = []
        github = await _mock_client(_discovery_responder(self.AUTHORED, requests))
        self.addAsyncCleanup(github.close)
        state = ghark.session.SessionState()

        service = ghark.server.SessionService(state, github)
        with self.assertLogs("ghark", "INFO") as logs:
            await service.discover(self.repo)
        listed = service.subscriptions()

        self.assertEqual(
            [watch.pr for watch in state.subscriptions()],
            [
                ghark.models.PullRequestRef("owner", "repo", 1),
                ghark.models.PullRequestRef("upstream", "repo", 4),
            ],
        )
        self.assertTrue(
            any(
                "found 2 PR(s): owner/repo#1, upstream/repo#4" in line
                for line in logs.output
            ),
            logs.output,
        )
        self.assertEqual(state.subscriptions()[0].cursors.timeline, "cursor-1")
        self.assertEqual(state.reviewers, frozenset({"me"}))
        self.assertEqual(len(listed["subscriptions"]), 2)
        self.assertEqual(requests.count("ViewerPullRequests"), 1)
        self.assertEqual(state.flush_pending().events, ())

    async def test_discover_logs_and_continues_outside_a_checkout(self) -> None:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        github = await _mock_client(_discovery_responder(self.AUTHORED))
        self.addAsyncCleanup(github.close)
        state = ghark.session.SessionState()

        with self.assertLogs("ghark", "WARNING") as logs:
            await ghark.server.SessionService(state, github).discover(
                pathlib.Path(directory)
            )

        self.assertEqual(state.subscriptions(), ())
        self.assertIn("Discovery skipped", logs.output[0])

    async def test_discover_logs_and_continues_on_github_failure(self) -> None:
        github = await _mock_client(lambda _: httpx.Response(502))
        self.addAsyncCleanup(github.close)
        state = ghark.session.SessionState()

        with self.assertLogs("ghark", "WARNING") as logs:
            await ghark.server.SessionService(state, github).discover(self.repo)

        self.assertEqual(state.subscriptions(), ())
        self.assertIn("502", logs.output[0])

    async def test_one_failed_baseline_does_not_stop_the_others(self) -> None:
        responder = _discovery_responder(self.AUTHORED)

        def respond(request: httpx.Request) -> httpx.Response:
            if json.loads(request.read())["variables"].get("number") == 1:
                return httpx.Response(500)
            return responder(request)

        github = await _mock_client(respond)
        self.addAsyncCleanup(github.close)
        state = ghark.session.SessionState()

        with self.assertLogs("ghark", "ERROR"):
            await ghark.server.SessionService(state, github).discover(self.repo)

        self.assertEqual(
            [str(watch.pr) for watch in state.subscriptions()], ["upstream/repo#4"]
        )

    async def test_discover_stops_subscribing_on_rate_limit(self) -> None:
        responder = _discovery_responder(self.AUTHORED)
        baseline_calls: list[int] = []

        def respond(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.read())
            if number := body["variables"].get("number"):
                baseline_calls.append(number)
                return httpx.Response(429, headers={"Retry-After": "60"})
            return responder(request)

        github = await _mock_client(respond)
        self.addAsyncCleanup(github.close)
        state = ghark.session.SessionState()

        with self.assertLogs("ghark", "WARNING") as logs:
            await ghark.server.SessionService(state, github).discover(self.repo)

        self.assertEqual(baseline_calls, [1])
        self.assertEqual(state.subscriptions(), ())
        self.assertTrue(
            any("rate limit" in line.lower() for line in logs.output),
            logs.output,
        )

    def test_discovery_import_does_not_load_http_or_pydantic_stack(self) -> None:
        script = (
            "import sys, ghark.discovery; "
            "forbidden = {'httpx', 'pydantic', 'graphql_query', 'jinja2', 'ghark.gh'}; "
            "loaded = sorted(forbidden.intersection(sys.modules)); "
            "assert not loaded, loaded"
        )
        subprocess.run([sys.executable, "-c", script], check=True, timeout=30)
