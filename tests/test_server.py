"""Tests for SessionService, MCP stdio server, status, and poll_now."""

import asyncio
import contextlib
import datetime
import json
import logging.handlers
import os
import pathlib
import sys
import tempfile
import unittest
import unittest.mock
from collections.abc import Sequence
from typing import Any

import anyio
import httpx
from _helpers import (
    _discovery_responder,
    _git,
    _mock_client,
    _pr_payload,
    _QuietGitHub,
    _SingleObservationGitHub,
    _snapshot,
)
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.shared.message import SessionMessage
from mcp.types import (
    CallToolResult,
    JSONRPCMessage,
    JSONRPCNotification,
    JSONRPCRequest,
    ListToolsRequest,
)

import ghark.channel
import ghark.config
import ghark.gh
import ghark.models
import ghark.server
import ghark.session
import ghark.store
import ghark.wake
import ghark.watcher


class SessionPersistenceServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.state_dir = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))

    async def test_restart_restores_watches_skips_discovery_and_catches_up_offline(
        self,
    ) -> None:
        cursor0 = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)
        cursor1 = datetime.datetime(2026, 1, 1, 1, 0, tzinfo=datetime.UTC)
        pr = ghark.models.PullRequestRef("owner", "repo", 1)
        saved_watch = ghark.models.WatchState.initial(pr, _snapshot(), "c1", cursor0)
        ghark.store.save_session(
            self.state_dir, "s-restart", (saved_watch,), frozenset({"reviewer"})
        )

        seen_cursors: list[str | None] = []
        flagged = anyio.Event()

        class CatchUpGitHub(_SingleObservationGitHub):
            async def observation(
                self, watch: ghark.models.WatchState
            ) -> ghark.models.PollResult:
                seen_cursors.append(watch.cursors.timeline)
                return ghark.models.PollResult(
                    snapshot=_snapshot(),
                    timeline_cursor="c2",
                    review_cursor=cursor1,
                    timeline_entries=(
                        ghark.models.CommentDetail(
                            actor="reviewer",
                            body="Left this while you were offline.",
                        ),
                    ),
                    review_comments=(),
                )

        state = ghark.session.SessionState()
        github = CatchUpGitHub()
        with (
            unittest.mock.patch(
                "ghark.server.owned_pull_requests",
                side_effect=AssertionError("git discovery should be skipped"),
            ) as discover_mock,
            unittest.mock.patch(
                "ghark.watcher.raise_flag",
                side_effect=lambda *_, **__: flagged.set(),
            ),
            self.assertLogs("ghark", "INFO") as logs,
        ):
            server = ghark.server.create_server(
                state=state,
                github=github,  # type: ignore[arg-type]
                channel=ghark.channel.ClaudeChannel(),
                settings=ghark.config.Settings(
                    github_token="test-token",
                    poll_interval=0.01,
                    batch_window=0,
                    discover=True,
                ),
                claude_session="s-restart",
                state_dir=self.state_dir,
            )
            async with server.lifespan(server):
                with anyio.fail_after(5):
                    await flagged.wait()

        discover_mock.assert_not_called()
        self.assertTrue(any("Restored 1 watch(es)" in line for line in logs.output))
        self.assertEqual(state.reviewers, frozenset({"reviewer"}))
        self.assertEqual([w.pr for w in state.subscriptions()], [pr])
        self.assertEqual(seen_cursors[0], "c1")

        batch = state.flush_pending()
        self.assertGreaterEqual(len(batch.events), 1)
        self.assertTrue(batch.events[0].actionable)
        assert isinstance(batch.events[0].detail, ghark.models.CommentDetail)
        self.assertEqual(
            batch.events[0].detail.body, "Left this while you were offline."
        )

    async def test_tools_persist_state_and_survive_save_oserror(self) -> None:
        cursor0 = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)
        cursor1 = datetime.datetime(2026, 1, 1, 0, 10, tzinfo=datetime.UTC)
        pr = ghark.models.PullRequestRef("owner", "repo", 12)

        class FakeGitHub:
            async def viewer_login(self) -> str:
                return "Reviewer"

            async def baseline(
                self, target: ghark.models.PullRequestRef
            ) -> ghark.models.WatchState:
                return ghark.models.WatchState.initial(
                    target, _snapshot(), "c0", cursor0
                )

            async def observations(
                self, watches: Sequence[ghark.models.WatchState]
            ) -> dict[ghark.models.PullRequestRef, ghark.models.PollResult | Exception]:
                return {
                    watch.pr: ghark.models.PollResult(
                        watch.snapshot,
                        watch.cursors.timeline,
                        watch.cursors.review,
                        (),
                        (),
                    )
                    for watch in watches
                }

        state = ghark.session.SessionState()
        server = ghark.server.create_server(
            state=state,
            github=FakeGitHub(),  # type: ignore[arg-type]
            channel=ghark.channel.ClaudeChannel(),
            settings=ghark.config.Settings(
                github_token="test-token", poll_interval=3600, discover=False
            ),
            claude_session="s-tools",
            state_dir=self.state_dir,
        )
        options = server.create_initialization_options(
            experimental_capabilities={"claude/channel": {}}
        )
        client_to_server_send, server_read = anyio.create_memory_object_stream[
            SessionMessage | Exception
        ](8)
        server_write, server_to_client_read = anyio.create_memory_object_stream[
            SessionMessage
        ](8)

        req_id = 0

        async def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            nonlocal req_id
            req_id += 1
            await client_to_server_send.send(
                SessionMessage(
                    JSONRPCMessage(
                        JSONRPCRequest(
                            jsonrpc="2.0",
                            id=req_id,
                            method="tools/call",
                            params={"name": name, "arguments": arguments},
                        )
                    )
                )
            )
            response = (await server_to_client_read.receive()).message.root
            return response.result["structuredContent"]

        async with (
            client_to_server_send,
            server_read,
            server_write,
            server_to_client_read,
            anyio.create_task_group() as tasks,
        ):
            tasks.start_soon(server.run, server_read, server_write, options)
            req_id += 1
            await client_to_server_send.send(
                SessionMessage(
                    JSONRPCMessage(
                        JSONRPCRequest(
                            jsonrpc="2.0",
                            id=req_id,
                            method="initialize",
                            params={
                                "protocolVersion": "2024-11-05",
                                "capabilities": {},
                                "clientInfo": {"name": "test", "version": "0"},
                            },
                        )
                    )
                )
            )
            await server_to_client_read.receive()
            await client_to_server_send.send(
                SessionMessage(
                    JSONRPCMessage(
                        JSONRPCNotification(
                            jsonrpc="2.0", method="notifications/initialized"
                        )
                    )
                )
            )

            # subscribe persists the new watch and reviewers.
            sub = await call_tool("subscribe", {"pr": "owner/repo#12"})
            self.assertEqual(sub["status"], "subscribed")
            loaded = ghark.store.load_session(self.state_dir, "s-tools")
            assert loaded is not None
            self.assertEqual([w.pr for w in loaded.watches], [pr])
            self.assertEqual(loaded.watches[0].cursors.timeline, "c0")
            self.assertEqual(loaded.reviewers, frozenset({"reviewer"}))

            # Poll advances live cursor without touching disk until pending_events.
            watch = state.watch(pr)
            assert watch is not None
            state.record_poll(
                watch,
                ghark.models.PollResult(
                    snapshot=_snapshot(),
                    timeline_cursor="c1",
                    review_cursor=cursor1,
                    timeline_entries=(
                        ghark.models.CommentDetail(
                            actor="reviewer",
                            body="Fix it.",
                        ),
                    ),
                    review_comments=(),
                ),
            )
            before_drain = ghark.store.load_session(self.state_dir, "s-tools")
            assert before_drain is not None
            self.assertEqual(before_drain.watches[0].cursors.timeline, "c0")

            # pending_events drains and commits the advanced cursor to disk.
            with unittest.mock.patch("ghark.server.clear_flag"):
                drained = await call_tool("pending_events", {})
            self.assertEqual(len(drained["events"]), 1)
            after_drain = ghark.store.load_session(self.state_dir, "s-tools")
            assert after_drain is not None
            self.assertEqual(after_drain.watches[0].cursors.timeline, "c1")

            # OSError during save logs an error without crashing the tool call.
            with (
                unittest.mock.patch(
                    "ghark.server.save_session", side_effect=OSError("disk full")
                ),
                self.assertLogs("ghark", "ERROR") as logs,
            ):
                unsub = await call_tool("unsubscribe", {"pr": "owner/repo#12"})
            self.assertEqual(unsub["status"], "unsubscribed")
            self.assertIn("s-tools", logs.output[0])

            # Normal unsubscribe/pending_events persists the empty watch list.
            with unittest.mock.patch("ghark.server.clear_flag"):
                await call_tool("pending_events", {})
            after_unsub = ghark.store.load_session(self.state_dir, "s-tools")
            assert after_unsub is not None
            self.assertEqual(after_unsub.watches, ())

            await client_to_server_send.aclose()

    async def test_empty_pending_events_does_not_create_state_file_or_disable_discovery(
        self,
    ) -> None:
        state = ghark.session.SessionState()
        server = ghark.server.create_server(
            state=state,
            github=_QuietGitHub(),  # type: ignore[arg-type]
            channel=ghark.channel.ClaudeChannel(),
            settings=ghark.config.Settings(
                github_token="test-token", poll_interval=3600, discover=False
            ),
            claude_session="s-rearm",
            state_dir=self.state_dir,
        )
        options = server.create_initialization_options(
            experimental_capabilities={"claude/channel": {}}
        )
        client_to_server_send, server_read = anyio.create_memory_object_stream[
            SessionMessage | Exception
        ](4)
        server_write, server_to_client_read = anyio.create_memory_object_stream[
            SessionMessage
        ](4)
        async with (
            client_to_server_send,
            server_read,
            server_write,
            server_to_client_read,
            anyio.create_task_group() as tasks,
        ):
            tasks.start_soon(server.run, server_read, server_write, options)
            await client_to_server_send.send(
                SessionMessage(
                    JSONRPCMessage(
                        JSONRPCRequest(
                            jsonrpc="2.0",
                            id=1,
                            method="initialize",
                            params={
                                "protocolVersion": "2024-11-05",
                                "capabilities": {},
                                "clientInfo": {"name": "test", "version": "0"},
                            },
                        )
                    )
                )
            )
            await server_to_client_read.receive()
            await client_to_server_send.send(
                SessionMessage(
                    JSONRPCMessage(
                        JSONRPCNotification(
                            jsonrpc="2.0", method="notifications/initialized"
                        )
                    )
                )
            )
            await client_to_server_send.send(
                SessionMessage(
                    JSONRPCMessage(
                        JSONRPCRequest(
                            jsonrpc="2.0",
                            id=2,
                            method="tools/call",
                            params={"name": "pending_events", "arguments": {}},
                        )
                    )
                )
            )
            resp = (await server_to_client_read.receive()).message.root
            self.assertEqual(
                resp.result["structuredContent"], {"events": [], "dropped_events": 0}
            )
            await client_to_server_send.aclose()

        self.assertFalse(ghark.store.state_file(self.state_dir, "s-rearm").exists())
        self.assertIsNone(ghark.store.load_session(self.state_dir, "s-rearm"))

    async def test_state_dir_isolates_state_json_and_pending_flag_from_xdg(
        self,
    ) -> None:
        global_dir = self.enterContext(tempfile.TemporaryDirectory())
        cursor0 = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)
        cursor1 = datetime.datetime(2026, 1, 1, 0, 5, tzinfo=datetime.UTC)
        pr = ghark.models.PullRequestRef("owner", "repo", 1)
        saved_watch = ghark.models.WatchState.initial(pr, _snapshot(), "c0", cursor0)
        ghark.store.save_session(
            self.state_dir, "s-iso", (saved_watch,), frozenset({"reviewer"})
        )

        flagged = anyio.Event()
        real_raise_flag = ghark.watcher.raise_flag

        def record_flag(*args: Any, **kwargs: Any) -> None:
            real_raise_flag(*args, **kwargs)
            flagged.set()

        class ReviewGitHub(_SingleObservationGitHub):
            async def observation(
                self, watch: ghark.models.WatchState
            ) -> ghark.models.PollResult:
                entries = (
                    (
                        ghark.models.CommentDetail(
                            actor="reviewer",
                            body="Fix it.",
                        ),
                    )
                    if watch.cursors.timeline == "c0"
                    else ()
                )
                return ghark.models.PollResult(_snapshot(), "c1", cursor1, entries, ())

        state = ghark.session.SessionState()
        with (
            unittest.mock.patch.dict(os.environ, {"XDG_STATE_HOME": global_dir}),
            unittest.mock.patch("ghark.watcher.raise_flag", side_effect=record_flag),
        ):
            server = ghark.server.create_server(
                state=state,
                github=ReviewGitHub(),  # type: ignore[arg-type]
                channel=ghark.channel.ClaudeChannel(),
                settings=ghark.config.Settings(
                    github_token="test-token",
                    poll_interval=3600,
                    batch_window=0,
                    discover=False,
                ),
                claude_session="s-iso",
                state_dir=self.state_dir,
            )
            flag_in_state_dir = ghark.wake.pending_flag(
                "s-iso", state_dir=self.state_dir
            )
            async with server.lifespan(server):
                with anyio.fail_after(5):
                    await flagged.wait()

            self.assertTrue(flag_in_state_dir.exists())
            self.assertFalse(
                (pathlib.Path(global_dir) / "ghark" / "s-iso.pending").exists()
            )
            ghark.server.SessionService(
                state,
                _QuietGitHub(),  # type: ignore[arg-type]
                "s-iso",
                self.state_dir,
            ).pending_events()
            self.assertFalse(flag_in_state_dir.exists())
            saved = ghark.store.load_session(self.state_dir, "s-iso")
            assert saved is not None
            self.assertEqual(saved.watches[0].cursors.timeline, "c1")

    async def test_invalid_claude_session_warns_and_serves_safely(self) -> None:
        state = ghark.session.SessionState()
        with self.assertLogs("ghark", "WARNING") as logs:
            server = ghark.server.create_server(
                state=state,
                github=_QuietGitHub(),  # type: ignore[arg-type]
                channel=ghark.channel.ClaudeChannel(),
                settings=ghark.config.Settings(
                    github_token="test-token", poll_interval=3600, discover=False
                ),
                claude_session="../bad",
                state_dir=self.state_dir,
            )
        self.assertTrue(any("../bad" in line for line in logs.output), logs.output)
        async with server.lifespan(server):
            result = await server.request_handlers[ListToolsRequest](ListToolsRequest())
        self.assertEqual(len(result.root.tools), 6)

    async def test_invalid_tool_arguments_return_tool_error(self) -> None:
        service = ghark.server.SessionService(
            ghark.session.SessionState(),
            _QuietGitHub(),  # type: ignore[arg-type]
        )
        missing = await service.dispatch("subscribe", {})
        self.assertIsInstance(missing, CallToolResult)
        assert isinstance(missing, CallToolResult)
        self.assertTrue(missing.isError)

        extra = await service.dispatch("pending_events", {"unexpected": 1})
        self.assertIsInstance(extra, CallToolResult)
        assert isinstance(extra, CallToolResult)
        self.assertTrue(extra.isError)
        self.assertEqual(
            await service.dispatch("pending_events", None),
            {"events": [], "dropped_events": 0},
        )
        self.assertEqual(list(self.state_dir.iterdir()), [])
        cwd = pathlib.Path.cwd()
        self.assertEqual(ghark.server._working_dir_candidates(cwd), (cwd,))

    async def test_discover_persists_watches_and_restart_restores_without_rediscovery(
        self,
    ) -> None:
        repo = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        _git(repo, "init", "--quiet", "--initial-branch=feature-a")
        _git(repo, "commit", "--quiet", "--allow-empty", "-m", "init")
        _git(repo, "remote", "add", "origin", "git@github.com:owner/repo.git")

        github = await _mock_client(
            _discovery_responder([("owner", "repo", 1, "feature-a")])
        )
        self.addAsyncCleanup(github.close)
        state = ghark.session.SessionState()

        await ghark.server.SessionService(
            state, github, "s-disc", self.state_dir
        ).discover(repo)
        saved = ghark.store.load_session(self.state_dir, "s-disc")
        assert saved is not None
        self.assertEqual([str(w.pr) for w in saved.watches], ["owner/repo#1"])

        restarted = ghark.session.SessionState()
        with unittest.mock.patch(
            "ghark.server.owned_pull_requests",
            side_effect=AssertionError("git discovery should not run on restart"),
        ) as discover_mock:
            server = ghark.server.create_server(
                state=restarted,
                github=_QuietGitHub(),  # type: ignore[arg-type]
                channel=ghark.channel.ClaudeChannel(),
                settings=ghark.config.Settings(
                    github_token="test-token",
                    poll_interval=3600,
                    discover=True,
                    project_dir=repo,
                ),
                claude_session="s-disc",
                state_dir=self.state_dir,
            )
            async with server.lifespan(server):
                await anyio.sleep(0.01)
        discover_mock.assert_not_called()
        self.assertEqual(
            [str(w.pr) for w in restarted.subscriptions()], ["owner/repo#1"]
        )

    def test_wake_lease_reports_ownership(self) -> None:
        with unittest.mock.patch.dict(
            os.environ, {"XDG_STATE_HOME": str(self.state_dir)}
        ):
            with ghark.server._wake_lease(None) as held:
                self.assertFalse(held)
            with (
                unittest.mock.patch.object(ghark.wake, "LEASE_WAIT", 0),
                ghark.server._wake_lease("s-lease") as first_held,
            ):
                self.assertTrue(first_held)
                with (
                    self.assertLogs("ghark", "WARNING"),
                    ghark.server._wake_lease("s-lease") as second_held,
                ):
                    self.assertFalse(second_held)
            with (
                unittest.mock.patch(
                    "ghark.server.server_lease", side_effect=OSError("no perms")
                ),
                self.assertLogs("ghark", "ERROR") as logs,
                ghark.server._wake_lease("s-err") as err_held,
            ):
                self.assertFalse(err_held)
            self.assertIn("s-err", logs.output[0])

    async def test_serve_disables_flag_and_state_dir_when_lease_not_held(self) -> None:
        for lease_held, expected_session, expected_state_dir in (
            (False, None, None),
            (True, "s-dup", self.state_dir / "ghark"),
        ):
            with self.subTest(lease_held=lease_held):
                captured: list[tuple[str | None, pathlib.Path | None]] = []

                class DummyServer:
                    def create_initialization_options(self, **_kwargs: Any) -> object:
                        return object()

                    async def run(self, *_args: Any) -> None:
                        return None

                def fake_create_server(
                    _state: Any,
                    _github: Any,
                    _channel: Any,
                    _settings: Any,
                    claude_session: str | None,
                    state_dir: pathlib.Path | None = None,
                    sink: list[tuple[str | None, pathlib.Path | None]] = captured,
                ) -> DummyServer:
                    sink.append((claude_session, state_dir))
                    return DummyServer()

                @contextlib.asynccontextmanager
                async def fake_stdio() -> Any:
                    yield (None, None)

                @contextlib.contextmanager
                def fake_lease(_session: str | None, held: bool = lease_held) -> Any:
                    yield held

                with (
                    unittest.mock.patch.dict(
                        os.environ, {"XDG_STATE_HOME": str(self.state_dir)}
                    ),
                    unittest.mock.patch(
                        "ghark.server.settings_from_env",
                        return_value=ghark.config.Settings(github_token="test-token"),
                    ),
                    unittest.mock.patch(
                        "ghark.server.claude_session_id", return_value="s-dup"
                    ),
                    unittest.mock.patch("ghark.server._wake_lease", fake_lease),
                    unittest.mock.patch(
                        "ghark.server.create_server", fake_create_server
                    ),
                    unittest.mock.patch("ghark.server.stdio_server", fake_stdio),
                ):
                    await ghark.server.serve()

                self.assertEqual(captured, [(expected_session, expected_state_dir)])


class MCPServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_stdio_server_lists_and_serves_tools(self) -> None:
        log_dir = self.enterContext(tempfile.TemporaryDirectory())
        log_file = pathlib.Path(log_dir) / "ghark.log"
        # Discovery runs in a directory that is not a checkout: it must fail
        # quietly, before any GitHub request, and leave the tools serving.
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "ghark"],
            env=os.environ
            | {
                "GH_TOKEN": "test-token",
                "GHARK_LOG_FILE": str(log_file),
                "CLAUDE_PROJECT_DIR": log_dir,
                "CLAUDE_CODE_SESSION_ID": "s1",
                "XDG_STATE_HOME": log_dir,
            },
            cwd=str(pathlib.Path.cwd()),
        )
        stale = pathlib.Path(log_dir) / "ghark" / "s1.pending"
        stale.parent.mkdir()
        stale.write_text("owner/repo#1\n")
        async with (
            asyncio.timeout(15),
            stdio_client(parameters) as (read_stream, write_stream),
            ClientSession(read_stream, write_stream) as client,
        ):
            await client.initialize()
            listed = await client.list_tools()
            subscriptions = await client.call_tool("subscriptions", {})
            pending = await client.call_tool("pending_events", {})
            status_res = await client.call_tool("status", {})
            poll_res = await client.call_tool("poll_now", {})
            unsubscribed = await client.call_tool(
                "unsubscribe", {"pr": "owner/repo#12"}
            )

        self.assertEqual(
            {tool.name for tool in listed.tools},
            {
                "subscribe",
                "unsubscribe",
                "subscriptions",
                "pending_events",
                "status",
                "poll_now",
            },
        )
        self.assertIn("pr", listed.tools[0].inputSchema["properties"])
        self.assertEqual(subscriptions.structuredContent, {"subscriptions": []})
        self.assertEqual(pending.structuredContent, {"events": [], "dropped_events": 0})
        self.assertEqual(status_res.structuredContent["host"], "github.com")
        self.assertEqual(status_res.structuredContent["watches"], [])
        self.assertIsNotNone(status_res.structuredContent["poller"])
        self.assertEqual(poll_res.structuredContent["polled_prs"], 0)
        self.assertEqual(poll_res.structuredContent["new_events"], 0)
        self.assertFalse(poll_res.structuredContent["rate_limited"])
        self.assertEqual(
            unsubscribed.structuredContent,
            {"status": "not_subscribed", "pr": "owner/repo#12"},
        )
        self.assertFalse(stale.exists())
        log = log_file.read_text()
        self.assertIn("ghark 0.1.0 started", log)
        self.assertIn(f"Discovery skipped in {log_dir}", log)
        self.assertIn("Client closed the connection; shutting down.", log)
        self.assertTrue(log.rstrip().endswith("ghark stopped."))

    async def test_tool_spec_registry_listing_and_dispatch_parity(self) -> None:
        specs = ghark.server._TOOL_SPECS
        registry = ghark.server._TOOL_REGISTRY
        mcp_tools = ghark.server._MCP_TOOLS

        self.assertEqual([spec.name for spec in specs], list(registry))
        self.assertEqual(
            [tool.name for tool in mcp_tools],
            [spec.name for spec in specs],
        )
        for tool, spec in zip(mcp_tools, specs, strict=True):
            self.assertEqual(tool.description, spec.description)
            self.assertEqual(tool.inputSchema, spec.args_model.model_json_schema())

        state = ghark.session.SessionState(reviewers=frozenset({"reviewer"}))
        github = await _mock_client(_discovery_responder([]))
        self.addAsyncCleanup(github.close)
        poller = ghark.watcher.PullRequestPoller(
            github=github,
            state=state,
            channel=ghark.channel.ClaudeChannel(),
            claude_session=None,
            interval=3600,
            batch_window=0,
        )
        service = ghark.server.SessionService(state, github, poller=poller)

        unknown = await service.dispatch("no_such_tool", {})
        self.assertIsInstance(unknown, CallToolResult)
        assert isinstance(unknown, CallToolResult)
        self.assertTrue(unknown.isError)
        self.assertIn("no_such_tool", unknown.content[0].text)

        sample_args: dict[str, dict[str, Any]] = {
            "subscribe": {"pr": "owner/repo#1"},
            "subscriptions": {},
            "pending_events": {},
            "status": {},
            "poll_now": {},
            "unsubscribe": {"pr": "owner/repo#1"},
        }
        self.assertEqual(set(sample_args), set(registry))
        for name, args in sample_args.items():
            with self.subTest(tool=name):
                res = await service.dispatch(name, args)
                self.assertIsInstance(res, dict)


class StatusAndPollNowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.state_dir = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))

    async def test_poll_now_requires_attached_poller(self) -> None:
        service = ghark.server.SessionService(
            ghark.session.SessionState(),
            _QuietGitHub(),  # type: ignore[arg-type]
        )
        result = await service.dispatch("poll_now", {})
        self.assertIsInstance(result, CallToolResult)
        assert isinstance(result, CallToolResult)
        self.assertTrue(result.isError)
        self.assertIn("Poller is not attached", result.content[0].text)

        status = await service.dispatch("status", {})
        assert isinstance(status, dict)
        self.assertIsNone(status["poller"])
        self.assertEqual(status["pending_events"], 0)
        self.assertEqual(status["dropped_events"], 0)

    async def test_poll_now_is_immediate_and_updates_status(self) -> None:
        cursor = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        state = ghark.session.SessionState(
            max_pending=1,
            reviewers=frozenset({"reviewer"}),
        )
        watch = ghark.models.WatchState.initial(
            pr,
            _snapshot(),
            "c0",
            cursor,
            wake_on=frozenset(
                {ghark.models.WakeTrigger.REVIEW, ghark.models.WakeTrigger.APPROVED}
            ),
            reviewers=frozenset({"alice"}),
        )
        state.subscribe(watch)

        class TwoCommentGitHub(_SingleObservationGitHub):
            def __init__(self) -> None:
                self.calls = 0

            async def observation(
                self, current: ghark.models.WatchState
            ) -> ghark.models.PollResult:
                self.calls += 1
                return ghark.models.PollResult(
                    snapshot=current.snapshot,
                    timeline_cursor="c1",
                    review_cursor=cursor + datetime.timedelta(seconds=5),
                    timeline_entries=(
                        ghark.models.CommentDetail(actor="alice", body="First"),
                        ghark.models.CommentDetail(actor="alice", body="Second"),
                    ),
                    review_comments=(),
                )

        github = TwoCommentGitHub()
        poller = ghark.watcher.PullRequestPoller(
            github=github,
            state=state,
            channel=ghark.channel.ClaudeChannel(),
            claude_session="s-poll-now",
            interval=30,
            batch_window=60,
            state_dir=self.state_dir,
        )
        service = ghark.server.SessionService(
            state,
            github,  # type: ignore[arg-type]
            claude_session="s-poll-now",
            state_dir=self.state_dir,
            poller=poller,
        )

        # Even with batch_window=60, poll_now completes immediately in 1 pass.
        with anyio.fail_after(2):
            summary = await service.dispatch("poll_now", {})
        assert isinstance(summary, dict)
        self.assertEqual(github.calls, 1)
        self.assertEqual(summary["polled_prs"], 1)
        self.assertEqual(summary["new_events"], 2)
        self.assertEqual(summary["pending_events"], 1)
        self.assertEqual(summary["next_delay_seconds"], 30)
        self.assertFalse(summary["rate_limited"])
        self.assertTrue(
            ghark.wake.pending_flag("s-poll-now", state_dir=self.state_dir).exists()
        )

        status = await service.dispatch("status", {})
        assert isinstance(status, dict)
        self.assertEqual(status["host"], "github.com")
        self.assertEqual(status["claude_session"], "s-poll-now")
        self.assertEqual(status["default_reviewers"], ["reviewer"])
        self.assertEqual(status["pending_events"], 1)
        self.assertEqual(status["dropped_events"], 1)
        self.assertEqual(status["pending_triggers"], {"review": ["owner/repo#12"]})
        self.assertEqual(len(status["watches"]), 1)
        watch_status = status["watches"][0]
        self.assertEqual(watch_status["pr"], "owner/repo#12")
        self.assertEqual(watch_status["status"], "OPEN")
        self.assertEqual(watch_status["head_oid"], "abc123")
        self.assertEqual(watch_status["checks"], "SUCCESS")
        self.assertEqual(watch_status["mergeable"], "MERGEABLE")
        self.assertEqual(watch_status["merge_state"], "CLEAN")
        self.assertEqual(watch_status["wake_on"], ["approved", "review"])
        self.assertEqual(watch_status["reviewers"], ["alice"])
        self.assertIsNotNone(status["poller"]["last_polled_at"])
        backoff = status["poller"]["backoff"]
        self.assertEqual(backoff["last_delay_seconds"], 30)
        self.assertFalse(backoff["last_rate_limited"])
        self.assertIsNone(backoff["last_retry_after_seconds"])

    async def test_poll_now_reports_rate_limit_backoff_in_status(self) -> None:
        cursor = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        state = ghark.session.SessionState(reviewers=frozenset({"reviewer"}))
        state.subscribe(ghark.models.WatchState.initial(pr, _snapshot(), "c0", cursor))

        class RateLimitedGitHub(_SingleObservationGitHub):
            async def observation(
                self, current: ghark.models.WatchState
            ) -> ghark.models.PollResult:
                raise ghark.gh.GitHubError(
                    "secondary rate limit",
                    retry_after=90.0,
                    transient=True,
                    rate_limited=True,
                )

        github = RateLimitedGitHub()
        poller = ghark.watcher.PullRequestPoller(
            github=github,
            state=state,
            channel=ghark.channel.ClaudeChannel(),
            claude_session=None,
            interval=30,
            batch_window=5,
        )
        service = ghark.server.SessionService(
            state,
            github,  # type: ignore[arg-type]
            poller=poller,
        )
        with self.assertLogs("ghark", "WARNING"):
            summary = await service.dispatch("poll_now", {})
        assert isinstance(summary, dict)
        self.assertTrue(summary["rate_limited"])
        self.assertGreaterEqual(summary["next_delay_seconds"], 90.0)

        status = await service.dispatch("status", {})
        assert isinstance(status, dict)
        backoff = status["poller"]["backoff"]
        self.assertEqual(backoff["consecutive_failures"], 1)
        self.assertTrue(backoff["last_rate_limited"])
        self.assertEqual(backoff["last_retry_after_seconds"], 90.0)
        self.assertGreaterEqual(backoff["last_delay_seconds"], 90.0)

    async def test_poll_and_poll_now_serialize_and_do_not_block_on_batch_window(
        self,
    ) -> None:
        cursor = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        state = ghark.session.SessionState(reviewers=frozenset({"reviewer"}))
        state.subscribe(ghark.models.WatchState.initial(pr, _snapshot(), "c0", cursor))

        first_started = anyio.Event()
        release_first = anyio.Event()
        in_flight = 0
        max_in_flight = 0
        call_count = 0

        class SerializedGitHub:
            async def viewer_login(self) -> str:
                return "reviewer"

            async def observations(
                self, watches: Sequence[ghark.models.WatchState]
            ) -> dict[ghark.models.PullRequestRef, ghark.models.PollResult | Exception]:
                nonlocal in_flight, max_in_flight, call_count
                call_count += 1
                current_call = call_count
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                try:
                    if current_call == 1:
                        first_started.set()
                        await release_first.wait()
                    watch = watches[0]
                    body = "first" if current_call == 1 else "second"
                    entries = (ghark.models.CommentDetail(actor="reviewer", body=body),)
                    return {
                        watch.pr: ghark.models.PollResult(
                            snapshot=watch.snapshot,
                            timeline_cursor=f"c{current_call}",
                            review_cursor=cursor
                            + datetime.timedelta(seconds=current_call),
                            timeline_entries=entries,
                            review_comments=(),
                        )
                    }
                finally:
                    in_flight -= 1

        delivered_bodies: list[str] = []

        class RecordingChannel(ghark.channel.ClaudeChannel):
            async def send(self, events: Sequence[ghark.models.ActivityEvent]) -> None:
                delivered_bodies.extend(e.detail.body for e in events)  # type: ignore[union-attr]

        poller = ghark.watcher.PullRequestPoller(
            github=SerializedGitHub(),
            state=state,
            channel=RecordingChannel(),
            claude_session=None,
            interval=30,
            batch_window=0.25,
        )

        poll_now_done = anyio.Event()
        poll_now_summary: list[ghark.watcher.PollSummary] = []

        async def run_poll_now() -> None:
            await first_started.wait()
            poll_now_summary.append(await poller.poll_now())
            poll_now_done.set()

        async def release_soon() -> None:
            await first_started.wait()
            await anyio.sleep(0.02)
            # poll_now must wait for the first pass to release _poll_lock.
            self.assertFalse(poll_now_done.is_set())
            release_first.set()

        with anyio.fail_after(3):
            async with anyio.create_task_group() as tg:
                tg.start_soon(poller.poll)
                tg.start_soon(run_poll_now)
                tg.start_soon(release_soon)

        self.assertEqual(max_in_flight, 1)
        self.assertEqual(len(poll_now_summary), 1)
        # poll() sees poll_now() already ran during batch_window and skips followup.
        self.assertEqual(call_count, 2)
        # FIFO channel delivery with zero duplicates: E1 before E2.
        self.assertEqual(delivered_bodies, ["first", "second"])

    async def test_poll_now_rate_limit_during_batch_window_is_not_clobbered(
        self,
    ) -> None:
        cursor = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        state = ghark.session.SessionState(reviewers=frozenset({"reviewer"}))
        state.subscribe(ghark.models.WatchState.initial(pr, _snapshot(), "c0", cursor))

        first_done = anyio.Event()
        calls = 0

        class Pass1ThenRateLimitGitHub:
            async def viewer_login(self) -> str:
                return "reviewer"

            async def observations(
                self, watches: Sequence[ghark.models.WatchState]
            ) -> dict[ghark.models.PullRequestRef, ghark.models.PollResult | Exception]:
                nonlocal calls
                calls += 1
                if calls == 1:
                    first_done.set()
                    watch = watches[0]
                    return {
                        watch.pr: ghark.models.PollResult(
                            snapshot=watch.snapshot,
                            timeline_cursor="c1",
                            review_cursor=cursor + datetime.timedelta(seconds=1),
                            timeline_entries=(
                                ghark.models.CommentDetail(actor="reviewer", body="E1"),
                            ),
                            review_comments=(),
                        )
                    }
                raise ghark.gh.GitHubError(
                    "rate limited",
                    retry_after=90.0,
                    transient=True,
                    rate_limited=True,
                )

        poller = ghark.watcher.PullRequestPoller(
            github=Pass1ThenRateLimitGitHub(),
            state=state,
            channel=ghark.channel.ClaudeChannel(),
            claude_session=None,
            interval=30,
            batch_window=0.05,
        )
        poll_delays: list[float] = []

        async def run_poll() -> None:
            poll_delays.append(await poller.poll())

        async def run_poll_now() -> None:
            await first_done.wait()
            await poller.poll_now()

        with self.assertLogs("ghark", "WARNING"), anyio.fail_after(3):
            async with anyio.create_task_group() as tg:
                tg.start_soon(run_poll)
                tg.start_soon(run_poll_now)

        self.assertEqual(calls, 2)
        self.assertEqual(poller.backoff.consecutive_failures, 1)
        self.assertTrue(poller.backoff.last_rate_limited)
        self.assertEqual(poller.backoff.last_retry_after, 90.0)
        self.assertGreaterEqual(poller.backoff.last_delay or 0.0, 90.0)
        self.assertGreater(poll_delays[0], 80.0)
        self.assertGreater(poller.status_dict()["backoff_remaining_seconds"], 80.0)
        self.assertNotIn("interval_seconds", poller.status_dict()["backoff"])

        # run() must also reschedule immediately if poll_now() backs off mid-sleep.
        poller2 = ghark.watcher.PullRequestPoller(
            github=Pass1ThenRateLimitGitHub(),
            state=state,
            channel=ghark.channel.ClaudeChannel(),
            claude_session=None,
            interval=30,
            batch_window=0,
        )
        now = 2_000.0
        recorded_sleeps: list[float] = []

        class _StopLoop(Exception):
            pass

        @contextlib.contextmanager
        def fake_move_on_after(seconds: float) -> Any:
            recorded_sleeps.append(seconds)
            if len(recorded_sleeps) == 1:
                poller2._schedule_next(75.0)
            else:
                raise _StopLoop
            yield anyio.CancelScope()

        poller2._next_poll_at = now + 30.0
        with (
            unittest.mock.patch("ghark.watcher._now", side_effect=lambda: now),
            unittest.mock.patch(
                "ghark.watcher.anyio.move_on_after", side_effect=fake_move_on_after
            ),
            self.assertRaises(_StopLoop),
        ):
            await poller2.run()
        self.assertEqual(recorded_sleeps, [30.0, 75.0])

    async def test_poll_now_survives_non_github_error_without_raising(self) -> None:
        cursor = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        state = ghark.session.SessionState(reviewers=frozenset({"reviewer"}))
        state.subscribe(ghark.models.WatchState.initial(pr, _snapshot(), "c0", cursor))

        class BrokenGitHub:
            async def viewer_login(self) -> str:
                return "reviewer"

            async def observations(
                self, watches: Sequence[ghark.models.WatchState]
            ) -> dict[ghark.models.PullRequestRef, ghark.models.PollResult | Exception]:
                raise RuntimeError("unexpected transport boom")

        poller = ghark.watcher.PullRequestPoller(
            github=BrokenGitHub(),
            state=state,
            channel=ghark.channel.ClaudeChannel(),
            claude_session=None,
            interval=30,
            batch_window=5,
        )
        with self.assertLogs("ghark", "ERROR"):
            summary = await poller.poll_now()
        self.assertEqual(summary.polled_prs, 1)
        self.assertEqual(summary.new_events, 0)
        self.assertEqual(summary.pending_events, 0)
        self.assertFalse(summary.rate_limited)

    async def test_status_distinguishes_empty_per_pr_overrides_from_defaults(
        self,
    ) -> None:
        cursor = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)
        pr_override = ghark.models.PullRequestRef("owner", "repo", 1)
        pr_inherit = ghark.models.PullRequestRef("owner", "repo", 2)
        state = ghark.session.SessionState(
            reviewers=frozenset({"default-rev"}),
            wake_on=frozenset({ghark.models.WakeTrigger.REVIEW}),
        )
        state.subscribe(
            ghark.models.WatchState.initial(
                pr_override,
                _snapshot(),
                "c0",
                cursor,
                wake_on=frozenset(),
                reviewers=frozenset(),
            )
        )
        state.subscribe(
            ghark.models.WatchState.initial(pr_inherit, _snapshot(), "c0", cursor)
        )
        service = ghark.server.SessionService(
            state,
            _QuietGitHub(),  # type: ignore[arg-type]
        )
        status = await service.dispatch("status", {})
        assert isinstance(status, dict)
        by_pr = {w["pr"]: w for w in status["watches"]}
        self.assertEqual(by_pr["owner/repo#1"]["wake_on"], [])
        self.assertEqual(by_pr["owner/repo#1"]["reviewers"], [])
        self.assertEqual(by_pr["owner/repo#2"]["wake_on"], ["review"])
        self.assertEqual(by_pr["owner/repo#2"]["reviewers"], ["default-rev"])

    async def test_poll_now_recovery_wakes_run_from_long_backoff_without_double_poll(
        self,
    ) -> None:
        cursor = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        state = ghark.session.SessionState(reviewers=frozenset({"reviewer"}))
        state.subscribe(ghark.models.WatchState.initial(pr, _snapshot(), "c0", cursor))

        backed_off = anyio.Event()
        third_poll = anyio.Event()
        poll_times: list[float] = []
        fail = True

        class RecoveringGitHub(_SingleObservationGitHub):
            async def observation(
                self, watch: ghark.models.WatchState
            ) -> ghark.models.PollResult:
                poll_times.append(anyio.current_time())
                if fail:
                    raise ghark.gh.GitHubError(
                        "429 Too Many Requests",
                        retry_after=3_600.0,
                        transient=True,
                        rate_limited=True,
                    )
                if len(poll_times) >= 3:
                    third_poll.set()
                return ghark.models.PollResult(
                    watch.snapshot, f"c{len(poll_times)}", cursor, (), ()
                )

        poller = ghark.watcher.PullRequestPoller(
            github=RecoveringGitHub(),  # type: ignore[arg-type]
            state=state,
            channel=ghark.channel.ClaudeChannel(),
            claude_session=None,
            interval=0.05,
            batch_window=0,
        )
        real_schedule = ghark.watcher.PullRequestPoller._schedule_next

        def notify_scheduled(
            self_poller: ghark.watcher.PullRequestPoller, delay: float
        ) -> None:
            real_schedule(self_poller, delay)
            if self_poller.backoff.consecutive_failures > 0:
                backed_off.set()

        with (
            self.assertLogs("ghark", "WARNING"),
            unittest.mock.patch.object(
                ghark.watcher.PullRequestPoller, "_schedule_next", notify_scheduled
            ),
            anyio.fail_after(2),
        ):
            async with anyio.create_task_group() as tg:
                tg.start_soon(poller.run)
                await backed_off.wait()
                self.assertGreater(
                    poller.status_dict()["backoff_remaining_seconds"], 3_000.0
                )

                # Recovery via poll_now() resets backoff and wakes run() early.
                fail = False
                summary = await poller.poll_now()
                self.assertFalse(summary.rate_limited)
                self.assertEqual(poller.status_dict()["backoff_remaining_seconds"], 0.0)
                # run() must wait ~interval rather than immediately double-polling.
                await anyio.sleep(0.015)
                self.assertEqual(len(poll_times), 2)

                # And run() must wake after ~interval instead of sleeping 3600s.
                await third_poll.wait()
                tg.cancel_scope.cancel()

        self.assertGreaterEqual(len(poll_times), 3)
        self.assertGreaterEqual(poll_times[2] - poll_times[1], 0.03)

    async def test_idle_poller_wakes_immediately_when_first_watch_is_subscribed(
        self,
    ) -> None:
        cursor = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)
        polled = anyio.Event()
        polled_prs: list[ghark.models.PullRequestRef] = []

        class WakeGitHub(_SingleObservationGitHub):
            async def baseline(
                self, pr: ghark.models.PullRequestRef
            ) -> ghark.models.WatchState:
                return ghark.models.WatchState.initial(pr, _snapshot(), "c0", cursor)

            async def observation(
                self, watch: ghark.models.WatchState
            ) -> ghark.models.PollResult:
                polled_prs.append(watch.pr)
                polled.set()
                return ghark.models.PollResult(watch.snapshot, "c1", cursor, (), ())

        github = WakeGitHub()
        state = ghark.session.SessionState(reviewers=frozenset({"reviewer"}))
        poller = ghark.watcher.PullRequestPoller(
            github=github,  # type: ignore[arg-type]
            state=state,
            channel=ghark.channel.ClaudeChannel(),
            claude_session=None,
            interval=3_600.0,
            batch_window=0,
        )
        service = ghark.server.SessionService(
            state,
            github,  # type: ignore[arg-type]
            poller=poller,
        )

        with anyio.fail_after(2):
            async with anyio.create_task_group() as tg:
                tg.start_soon(poller.run)
                # Let run() start idle and enter its 3600s wait.
                await anyio.sleep(0.02)
                self.assertFalse(polled.is_set())
                result = await service.subscribe("owner/repo#12")
                self.assertEqual(result["status"], "subscribed")
                await polled.wait()
                tg.cancel_scope.cancel()

        self.assertEqual(polled_prs, [ghark.models.PullRequestRef("owner", "repo", 12)])

    async def test_poll_now_during_batch_window_cuts_short_sleep_without_duplicate_flag(
        self,
    ) -> None:
        cursor = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        state = ghark.session.SessionState(reviewers=frozenset({"reviewer"}))
        state.subscribe(ghark.models.WatchState.initial(pr, _snapshot(), "c0", cursor))

        pass1_done = anyio.Event()
        calls = 0

        class BurstGitHub(_SingleObservationGitHub):
            async def observation(
                self, watch: ghark.models.WatchState
            ) -> ghark.models.PollResult:
                nonlocal calls
                calls += 1
                if calls == 1:
                    pass1_done.set()
                return ghark.models.PollResult(
                    watch.snapshot,
                    f"c{calls}",
                    cursor + datetime.timedelta(seconds=calls),
                    (ghark.models.CommentDetail(actor="reviewer", body=f"E{calls}"),),
                    (),
                )

        delivered: list[str] = []

        class RecordingChannel(ghark.channel.ClaudeChannel):
            async def send(
                self, events: tuple[ghark.models.ActivityEvent, ...]
            ) -> None:
                delivered.extend(e.detail.body for e in events)  # type: ignore[union-attr]

        poller = ghark.watcher.PullRequestPoller(
            github=BurstGitHub(),  # type: ignore[arg-type]
            state=state,
            channel=RecordingChannel(),
            claude_session="s-coalesce",
            interval=30,
            batch_window=5.0,
            state_dir=self.state_dir,
        )

        async def call_poll_now_mid_window() -> None:
            await pass1_done.wait()
            await anyio.sleep(0.02)
            await poller.poll_now()

        with (
            unittest.mock.patch(
                "ghark.watcher.raise_flag", wraps=ghark.watcher.raise_flag
            ) as flag_spy,
            anyio.fail_after(2),
        ):
            async with anyio.create_task_group() as tg:
                tg.start_soon(poller.poll)
                tg.start_soon(call_poll_now_mid_window)

        self.assertEqual(calls, 2)
        self.assertEqual(flag_spy.call_count, 1)
        self.assertEqual(delivered, ["E1", "E2"])
        self.assertIsNone(poller._coalesce_interrupt)

    async def test_cancelled_poll_now_during_batch_window_preserves_poll_completion(
        self,
    ) -> None:
        cursor = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        state = ghark.session.SessionState(reviewers=frozenset({"reviewer"}))
        state.subscribe(ghark.models.WatchState.initial(pr, _snapshot(), "c0", cursor))

        pass1_done = anyio.Event()
        poll_now_entered = anyio.Event()
        calls = 0

        class CancelMidWindowGitHub(_SingleObservationGitHub):
            async def observation(
                self, watch: ghark.models.WatchState
            ) -> ghark.models.PollResult:
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise ghark.gh.GitHubError(
                        "503 Service Unavailable", retry_after=90.0, transient=True
                    )
                if calls == 2:
                    pass1_done.set()
                    return ghark.models.PollResult(
                        watch.snapshot,
                        "c1",
                        cursor + datetime.timedelta(seconds=1),
                        (ghark.models.CommentDetail(actor="reviewer", body="E1"),),
                        (),
                    )
                if calls == 3:
                    poll_now_entered.set()
                    await anyio.sleep(10)
                return ghark.models.PollResult(
                    watch.snapshot,
                    "c2",
                    cursor + datetime.timedelta(seconds=2),
                    (ghark.models.CommentDetail(actor="reviewer", body="E2"),),
                    (),
                )

        delivered: list[str] = []

        class RecordingChannel(ghark.channel.ClaudeChannel):
            async def send(
                self, events: tuple[ghark.models.ActivityEvent, ...]
            ) -> None:
                delivered.extend(e.detail.body for e in events)  # type: ignore[union-attr]

        poller = ghark.watcher.PullRequestPoller(
            github=CancelMidWindowGitHub(),  # type: ignore[arg-type]
            state=state,
            channel=RecordingChannel(),
            claude_session="s-cancel",
            interval=30,
            batch_window=0.05,
            state_dir=self.state_dir,
        )

        # Put poller into backoff first.
        with self.assertLogs("ghark", "WARNING"):
            await poller.poll()
        self.assertEqual(poller.backoff.consecutive_failures, 1)
        self.assertGreater(poller.status_dict()["backoff_remaining_seconds"], 80.0)

        async def run_cancelled_poll_now() -> None:
            await pass1_done.wait()
            await anyio.sleep(0.01)
            with anyio.CancelScope() as scope:

                async def cancel_once_in_flight() -> None:
                    await poll_now_entered.wait()
                    scope.cancel()

                async with anyio.create_task_group() as inner:
                    inner.start_soon(cancel_once_in_flight)
                    await poller.poll_now()

        with anyio.fail_after(3):
            async with anyio.create_task_group() as tg:
                tg.start_soon(poller.poll)
                tg.start_soon(run_cancelled_poll_now)

        # Call 1: backoff, call 2: pass 1, call 3: cancelled poll_now, call 4: pass 2.
        self.assertEqual(calls, 4)
        self.assertEqual(delivered, ["E1", "E2"])
        self.assertTrue(
            ghark.wake.pending_flag("s-cancel", state_dir=self.state_dir).exists()
        )
        self.assertEqual(poller.backoff.consecutive_failures, 0)
        self.assertEqual(poller.status_dict()["backoff_remaining_seconds"], 0.0)
        self.assertIsNone(poller._coalesce_interrupt)

    async def test_mid_poll_unsubscribe_filters_error_from_backoff_policy(self) -> None:
        cursor = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        state = ghark.session.SessionState(reviewers=frozenset({"reviewer"}))
        state.subscribe(ghark.models.WatchState.initial(pr, _snapshot(), "c0", cursor))

        class UnsubMidPollGitHub:
            async def viewer_login(self) -> str:
                return "reviewer"

            async def observations(
                self, watches: Sequence[ghark.models.WatchState]
            ) -> dict[ghark.models.PullRequestRef, ghark.models.PollResult | Exception]:
                state.unsubscribe(pr)
                return {
                    pr: ghark.gh.GitHubError(
                        "429 Too Many Requests",
                        retry_after=90.0,
                        transient=True,
                        rate_limited=True,
                    )
                }

        poller = ghark.watcher.PullRequestPoller(
            github=UnsubMidPollGitHub(),
            state=state,
            channel=ghark.channel.ClaudeChannel(),
            claude_session=None,
            interval=30,
            batch_window=0,
        )

        with self.assertNoLogs("ghark"):
            delay = await poller.poll()

        self.assertEqual(delay, 30)
        self.assertEqual(poller.backoff.consecutive_failures, 0)
        self.assertFalse(poller.backoff.last_rate_limited)
        self.assertIsNone(poller.backoff.last_retry_after)
        self.assertEqual(poller.status_dict()["backoff_remaining_seconds"], 0.0)

    async def test_session_service_subscriptions_does_not_block_outside_create_server(
        self,
    ) -> None:
        service = ghark.server.SessionService(
            ghark.session.SessionState(),
            _QuietGitHub(),  # type: ignore[arg-type]
        )
        with anyio.fail_after(1):
            result = await service.dispatch("subscriptions", {})
        self.assertEqual(result, {"subscriptions": []})

    async def test_explicit_subscribe_overrides_win_when_discovery_starts_first(
        self,
    ) -> None:
        wt = ghark.models.WakeTrigger
        cursor = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        discovery_in_baseline = anyio.Event()
        release_discovery = anyio.Event()
        explicit_in_baseline = anyio.Event()
        release_explicit = anyio.Event()
        baseline_calls = 0

        class RacingGitHub:
            async def viewer_login(self) -> str:
                return "me"

            async def baseline(
                self, target: ghark.models.PullRequestRef
            ) -> ghark.models.WatchState:
                nonlocal baseline_calls
                baseline_calls += 1
                call = baseline_calls
                if call == 1:
                    discovery_in_baseline.set()
                    await release_discovery.wait()
                else:
                    explicit_in_baseline.set()
                    await release_explicit.wait()
                return ghark.models.WatchState.initial(
                    target, _snapshot(), f"c{call}", cursor
                )

        state = ghark.session.SessionState(reviewers=frozenset({"me"}))
        service = ghark.server.SessionService(
            state,
            RacingGitHub(),  # type: ignore[arg-type]
        )
        explicit_result: list[dict[str, Any]] = []

        async def run_discovery() -> None:
            await service.discover(self.state_dir)

        async def run_explicit() -> None:
            await discovery_in_baseline.wait()
            explicit_result.append(
                await service.subscribe(
                    "owner/repo#12",
                    wake_on="+approved",
                    reviewers=["alice"],
                )
            )

        async def orchestrate() -> None:
            await explicit_in_baseline.wait()
            # Let discovery's baseline finish FIRST; it must yield to explicit.
            release_discovery.set()
            await anyio.sleep(0.02)
            release_explicit.set()

        with (
            unittest.mock.patch(
                "ghark.server.resolve_checkout_dir", return_value=self.state_dir
            ),
            unittest.mock.patch("ghark.server.owned_pull_requests", return_value=(pr,)),
            anyio.fail_after(3),
        ):
            async with anyio.create_task_group() as tg:
                tg.start_soon(run_discovery)
                tg.start_soon(run_explicit)
                tg.start_soon(orchestrate)

        self.assertEqual(explicit_result[0]["status"], "subscribed")
        watch = state.watch(pr)
        assert watch is not None
        self.assertEqual(
            watch.policy.wake_on, ghark.models.DEFAULT_WAKE_TRIGGERS | {wt.APPROVED}
        )
        self.assertEqual(watch.policy.reviewers, frozenset({"alice"}))

    async def test_discovery_skips_baseline_when_explicit_subscribe_in_flight(
        self,
    ) -> None:
        wt = ghark.models.WakeTrigger
        cursor = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        explicit_started = anyio.Event()
        release_first = anyio.Event()
        baseline_calls = 0

        class ExplicitFirstGitHub:
            async def viewer_login(self) -> str:
                return "me"

            async def baseline(
                self, target: ghark.models.PullRequestRef
            ) -> ghark.models.WatchState:
                nonlocal baseline_calls
                baseline_calls += 1
                explicit_started.set()
                await release_first.wait()
                return ghark.models.WatchState.initial(
                    target, _snapshot(), "c0", cursor
                )

        state = ghark.session.SessionState(reviewers=frozenset({"me"}))
        service = ghark.server.SessionService(
            state,
            ExplicitFirstGitHub(),  # type: ignore[arg-type]
        )

        async def run_explicit() -> None:
            res = await service.subscribe(
                "owner/repo#12", wake_on="+labeled", reviewers=["bob"]
            )
            self.assertEqual(res["status"], "subscribed")

        async def run_discovery() -> None:
            await explicit_started.wait()
            await service.discover(self.state_dir)
            release_first.set()

        with (
            unittest.mock.patch(
                "ghark.server.resolve_checkout_dir", return_value=self.state_dir
            ),
            unittest.mock.patch("ghark.server.owned_pull_requests", return_value=(pr,)),
            anyio.fail_after(3),
        ):
            async with anyio.create_task_group() as tg:
                tg.start_soon(run_explicit)
                tg.start_soon(run_discovery)

        self.assertEqual(baseline_calls, 1)
        watch = state.watch(pr)
        assert watch is not None
        self.assertEqual(
            watch.policy.wake_on, ghark.models.DEFAULT_WAKE_TRIGGERS | {wt.LABELED}
        )
        self.assertEqual(watch.policy.reviewers, frozenset({"bob"}))

    async def test_subscribe_updates_policy_without_committing_unclaimed_cursors(
        self,
    ) -> None:
        wt = ghark.models.WakeTrigger
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        t0 = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)

        class StubGitHub:
            async def viewer_login(self) -> str:
                return "me"

            async def baseline(
                self, target: ghark.models.PullRequestRef
            ) -> ghark.models.WatchState:
                return ghark.models.WatchState.initial(target, _snapshot(), "c0", t0)

        state = ghark.session.SessionState(reviewers=frozenset({"me"}))
        service = ghark.server.SessionService(
            state,
            StubGitHub(),  # type: ignore[arg-type]
            claude_session="s1",
            state_dir=self.state_dir,
        )
        await service.subscribe("owner/repo#12")
        watch0 = state.watch(pr)
        assert watch0 is not None

        # Simulate a poll advancing live cursor to c1 with an unread event.
        state.record_poll(
            watch0,
            ghark.models.PollResult(
                _snapshot(),
                "c1",
                t0 + datetime.timedelta(seconds=30),
                (ghark.models.CommentDetail(actor="me", body="Fix this"),),
                (),
            ),
        )
        self.assertEqual(state.pending_count(), 1)

        # Updating policy via subscribe preserves live cursor c1, persists the
        # new policy, and keeps the committed checkpoint at c0 until drain.
        updated = await service.subscribe(
            "owner/repo#12", wake_on="+reopened", reviewers=["alice"]
        )
        self.assertEqual(updated["status"], "updated")
        self.assertEqual(updated["reviewers"], ["alice"])
        self.assertIn("reopened", updated["wake_on"])

        live_watch = state.watch(pr)
        assert live_watch is not None
        self.assertEqual(live_watch.cursors.timeline, "c1")

        saved_before_drain = ghark.store.load_session(self.state_dir, "s1")
        assert saved_before_drain is not None
        self.assertEqual(saved_before_drain.watches[0].cursors.timeline, "c0")
        self.assertEqual(
            saved_before_drain.watches[0].policy.reviewers, frozenset({"alice"})
        )
        self.assertEqual(
            saved_before_drain.watches[0].policy.wake_on,
            ghark.models.DEFAULT_WAKE_TRIGGERS | {wt.REOPENED},
        )

        # Draining commits c1 while keeping the updated policy.
        service.pending_events()
        saved_after_drain = ghark.store.load_session(self.state_dir, "s1")
        assert saved_after_drain is not None
        self.assertEqual(saved_after_drain.watches[0].cursors.timeline, "c1")
        self.assertEqual(
            saved_after_drain.watches[0].policy.reviewers, frozenset({"alice"})
        )

    def test_log_signal_and_exit_writes_to_stderr_and_log_file(self) -> None:
        import signal

        log_path = self.state_dir / "signal.log"
        written: list[tuple[int, bytes]] = []

        def fake_write(fd: int, data: bytes) -> int:
            written.append((fd, data))
            return len(data)

        file_handler = logging.handlers.RotatingFileHandler(
            log_path, maxBytes=100_000, backupCount=1
        )
        try:
            file_fd = file_handler.stream.fileno()
            with (
                unittest.mock.patch.object(
                    ghark.server, "_log_file_handler", file_handler
                ),
                unittest.mock.patch.object(ghark.server.logger, "warning") as log_warn,
                unittest.mock.patch("os.write", side_effect=fake_write),
                unittest.mock.patch("signal.signal") as set_sig,
                unittest.mock.patch("os.kill") as do_kill,
            ):
                ghark.server._log_signal_and_exit(signal.SIGTERM, None)
        finally:
            file_handler.close()

        log_warn.assert_not_called()
        fds = [fd for fd, _ in written]
        self.assertIn(file_fd, fds)
        pid_bytes = str(os.getpid()).encode()
        self.assertTrue(
            any(b"SIGTERM" in data and pid_bytes in data for _, data in written),
            written,
        )
        set_sig.assert_called_once_with(signal.SIGTERM, signal.SIG_DFL)
        do_kill.assert_called_once_with(os.getpid(), signal.SIGTERM)

    async def test_subscribe_rejects_already_merged_or_closed_without_reopened(
        self,
    ) -> None:
        state_payload = {"state": "MERGED", "merged": True}

        def respond(request: httpx.Request) -> httpx.Response:
            query = json.loads(request.read())["query"]
            if "PullRequest" not in query:
                return httpx.Response(200, json={"data": {"viewer": {"login": "me"}}})
            pr_record = _pr_payload(timeline_items={"pageInfo": {"endCursor": "c0"}})
            pr_record["state"] = state_payload["state"]
            pr_record["merged"] = state_payload["merged"]
            return httpx.Response(
                200, json={"data": {"repository": {"pullRequest": pr_record}}}
            )

        client = await _mock_client(respond)
        try:
            service = ghark.server.SessionService(
                ghark.session.SessionState(), client, host="github.com"
            )
            merged_res = await service.dispatch("subscribe", {"pr": "owner/repo#12"})
            assert isinstance(merged_res, CallToolResult)
            self.assertTrue(merged_res.isError)
            self.assertIn("already merged", merged_res.content[0].text)
            self.assertEqual(service.state.subscriptions(), ())

            state_payload["state"] = "CLOSED"
            state_payload["merged"] = False
            closed_res = await service.dispatch("subscribe", {"pr": "owner/repo#12"})
            assert isinstance(closed_res, CallToolResult)
            self.assertTrue(closed_res.isError)
            self.assertIn("already closed", closed_res.content[0].text)

            reopen_res = await service.dispatch(
                "subscribe", {"pr": "owner/repo#12", "wake_on": "+reopened"}
            )
            self.assertIsInstance(reopen_res, dict)
            assert isinstance(reopen_res, dict)
            self.assertEqual(reopen_res["status"], "subscribed")
        finally:
            await client.close()
