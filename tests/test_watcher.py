"""Tests for PullRequestPoller, BackoffPolicy, wake flags, and ClaudeChannel."""

import contextlib
import dataclasses
import datetime
import json
import os
import tempfile
import unittest
import unittest.mock
from collections.abc import Sequence
from typing import Any

import anyio
import httpx
from _helpers import (
    _mock_client,
    _QuietGitHub,
    _SingleObservationGitHub,
    _snapshot,
)
from mcp.server.models import InitializationOptions
from mcp.server.session import ServerSession
from mcp.shared.message import SessionMessage
from mcp.types import (
    JSONRPCMessage,
    JSONRPCNotification,
    JSONRPCRequest,
    ListToolsRequest,
    PingRequest,
    ServerCapabilities,
)

import ghark.channel
import ghark.config
import ghark.gh
import ghark.models
import ghark.server
import ghark.session
import ghark.wake
import ghark.watcher


class PollerWakeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            unittest.mock.patch.dict(os.environ, {"XDG_STATE_HOME": directory})
        )
        self.flag = ghark.wake.pending_flag("s1")

    def poller(
        self, state: ghark.session.SessionState, session: str | None = "s1"
    ) -> ghark.watcher.PullRequestPoller:
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        entries = (
            ghark.models.CommentDetail(actor="reviewer", body="Rename this."),
            ghark.models.CommentDetail(actor="stranger", body="Nice."),
        )

        class GitHub(_SingleObservationGitHub):
            async def observation(
                self, watch: ghark.models.WatchState
            ) -> ghark.models.PollResult:
                new_entries = entries if watch.cursors.timeline is None else ()
                return ghark.models.PollResult(
                    _snapshot(), "next", cursor, new_entries, ()
                )

        return ghark.watcher.PullRequestPoller(
            github=GitHub(),  # type: ignore[arg-type]
            state=state,
            channel=ghark.channel.ClaudeChannel(),
            claude_session=session,
            interval=30,
            batch_window=0,
        )

    def subscribed_state(self) -> ghark.session.SessionState:
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        state = ghark.session.SessionState(reviewers=frozenset({"reviewer"}))
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        state.subscribe(ghark.models.WatchState.initial(pr, _snapshot(), None, cursor))
        return state

    async def test_review_request_raises_the_flag_with_its_pr(self) -> None:
        state = self.subscribed_state()

        await self.poller(state).poll()

        self.assertEqual(
            json.loads(self.flag.read_text()),
            {
                "version": ghark.wake.FLAG_VERSION,
                "lease_pid": os.getpid(),
                "triggers": {"review": ["owner/repo#12"]},
            },
        )
        self.assertEqual(len(state.flush_pending().events), 2)

    async def test_pending_events_lowers_the_flag(self) -> None:
        state = self.subscribed_state()
        await self.poller(state).poll()

        drained = ghark.server.SessionService(
            state,
            _QuietGitHub(),  # type: ignore[arg-type]
            "s1",
        ).pending_events()

        self.assertEqual(len(drained["events"]), 2)
        self.assertFalse(self.flag.exists())

    async def test_no_flag_when_drained_during_the_batch_window(self) -> None:
        state = self.subscribed_state()
        poller = self.poller(state)
        poller.batch_window = 0.05
        sent: list[tuple[ghark.models.ActivityEvent, ...]] = []

        class RecordingChannel(ghark.channel.ClaudeChannel):
            async def send(
                self, events: tuple[ghark.models.ActivityEvent, ...]
            ) -> None:
                sent.append(events)

        poller.channel = RecordingChannel()

        async with anyio.create_task_group() as tg:
            tg.start_soon(poller.poll)
            await anyio.sleep(0.01)
            ghark.server.SessionService(
                state,
                _QuietGitHub(),  # type: ignore[arg-type]
                "s1",
            ).pending_events()

        self.assertFalse(self.flag.exists())
        self.assertEqual(sent, [])

    async def test_batch_window_coalesces_followup_events_into_one_message(
        self,
    ) -> None:
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        state = self.subscribed_state()
        first = (ghark.models.CommentDetail(actor="reviewer", body="First note."),)
        followup = (ghark.models.CommentDetail(actor="reviewer", body="Second note."),)
        polls = iter([("c1", first), ("c2", followup)])

        class BurstGitHub(_SingleObservationGitHub):
            async def observation(
                self, watch: ghark.models.WatchState
            ) -> ghark.models.PollResult:
                next_cursor, entries = next(polls)
                return ghark.models.PollResult(
                    _snapshot(), next_cursor, cursor, entries, ()
                )

        sent: list[tuple[ghark.models.ActivityEvent, ...]] = []

        class RecordingChannel(ghark.channel.ClaudeChannel):
            async def send(
                self, events: tuple[ghark.models.ActivityEvent, ...]
            ) -> None:
                sent.append(events)

        poller = ghark.watcher.PullRequestPoller(
            github=BurstGitHub(),  # type: ignore[arg-type]
            state=state,
            channel=RecordingChannel(),
            claude_session="s1",
            interval=30,
            batch_window=0.01,
        )
        await poller.poll()

        self.assertEqual(len(sent), 1)
        (message,) = ghark.channel.ChannelMessage.from_events(sent[0])
        self.assertEqual(message.event_count, 2)
        self.assertIn("First note.", message.content)
        self.assertIn("Second note.", message.content)
        self.assertEqual(
            json.loads(self.flag.read_text()),
            {
                "version": ghark.wake.FLAG_VERSION,
                "lease_pid": os.getpid(),
                "triggers": {"review": ["owner/repo#12"]},
            },
        )

    async def test_failed_flag_write_is_retried_on_the_next_poll(self) -> None:
        state = self.subscribed_state()
        poller = self.poller(state)
        with (
            unittest.mock.patch("ghark.watcher.raise_flag", side_effect=OSError),
            self.assertLogs("ghark", "ERROR"),
        ):
            await poller.poll()
        self.assertFalse(self.flag.exists())

        poller.github = _QuietGitHub()  # type: ignore[assignment]
        await poller.poll()

        self.assertEqual(
            json.loads(self.flag.read_text()),
            {
                "version": ghark.wake.FLAG_VERSION,
                "lease_pid": os.getpid(),
                "triggers": {"review": ["owner/repo#12"]},
            },
        )

    async def test_no_flag_without_requests(self) -> None:
        await self.poller(ghark.session.SessionState()).poll()

        self.assertFalse(self.flag.exists())

    async def test_no_flag_outside_claude_code(self) -> None:
        await self.poller(self.subscribed_state(), session=None).poll()

        self.assertFalse(ghark.wake.ghark_state_dir().exists())

    async def test_merged_and_closed_results_raise_and_clear_the_flag(self) -> None:
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        cases = [
            (
                ghark.models.PullRequestStatus.MERGED,
                ghark.models.ActivityKind.MERGED,
                {"merged": ["owner/repo#12"]},
            ),
            (
                ghark.models.PullRequestStatus.CLOSED,
                ghark.models.ActivityKind.CLOSED,
                {"closed": ["owner/repo#12"]},
            ),
        ]
        for status, kind, expected_triggers in cases:
            with self.subTest(kind=kind):
                state = self.subscribed_state()
                snapshot = dataclasses.replace(_snapshot(), status=status)
                entry = ghark.models.LifecycleDetail(kind, "reviewer")

                class OutcomeGitHub(_SingleObservationGitHub):
                    async def observation(
                        self,
                        watch: ghark.models.WatchState,
                        snap: ghark.models.PullRequestSnapshot = snapshot,
                        item: ghark.models.TimelineDetail = entry,
                    ) -> ghark.models.PollResult:
                        return ghark.models.PollResult(
                            snap, "next", cursor, (item,), ()
                        )

                poller = ghark.watcher.PullRequestPoller(
                    github=OutcomeGitHub(),  # type: ignore[arg-type]
                    state=state,
                    channel=ghark.channel.ClaudeChannel(),
                    claude_session="s1",
                    interval=30,
                    batch_window=0,
                )
                await poller.poll()

                self.assertEqual(
                    json.loads(self.flag.read_text()),
                    {
                        "version": ghark.wake.FLAG_VERSION,
                        "lease_pid": os.getpid(),
                        "triggers": expected_triggers,
                    },
                )
                self.assertEqual(state.subscriptions(), ())

                drained = ghark.server.SessionService(
                    state,
                    _QuietGitHub(),  # type: ignore[arg-type]
                    "s1",
                ).pending_events()

                self.assertEqual([event["kind"] for event in drained["events"]], [kind])
                self.assertFalse(self.flag.exists())

    async def test_batch_window_followup_polls_only_active_non_terminal_prs(
        self,
    ) -> None:
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        pr_active = ghark.models.PullRequestRef("owner", "repo", 1)
        pr_quiet = ghark.models.PullRequestRef("owner", "repo", 2)
        pr_merged = ghark.models.PullRequestRef("owner", "repo", 3)

        state = ghark.session.SessionState(reviewers=frozenset({"reviewer"}))
        for pr in (pr_active, pr_quiet, pr_merged):
            state.subscribe(
                ghark.models.WatchState.initial(pr, _snapshot(), "c0", cursor)
            )

        polled_batches: list[list[ghark.models.PullRequestRef]] = []

        class BatchGitHub:
            async def viewer_login(self) -> str:
                return "reviewer"

            async def observations(
                self, watches: list[ghark.models.WatchState]
            ) -> dict[ghark.models.PullRequestRef, ghark.models.PollResult | Exception]:
                call_index = len(polled_batches)
                polled_batches.append([watch.pr for watch in watches])
                out: dict[
                    ghark.models.PullRequestRef, ghark.models.PollResult | Exception
                ] = {}
                for watch in watches:
                    if watch.pr == pr_active:
                        note = "Pass 1 note." if call_index == 0 else "Pass 2 note."
                        out[watch.pr] = ghark.models.PollResult(
                            _snapshot(),
                            f"c{call_index + 1}",
                            cursor,
                            (ghark.models.CommentDetail(actor="reviewer", body=note),),
                            (),
                        )
                    elif watch.pr == pr_merged:
                        merged_snapshot = dataclasses.replace(
                            _snapshot(), status=ghark.models.PullRequestStatus.MERGED
                        )
                        out[watch.pr] = ghark.models.PollResult(
                            merged_snapshot,
                            "c1",
                            cursor,
                            (
                                ghark.models.LifecycleDetail(
                                    ghark.models.ActivityKind.MERGED, "reviewer"
                                ),
                            ),
                            (),
                        )
                    else:
                        out[watch.pr] = ghark.models.PollResult(
                            _snapshot(), "c0", cursor, (), ()
                        )
                return out

        sent: list[tuple[ghark.models.ActivityEvent, ...]] = []

        class RecordingChannel(ghark.channel.ClaudeChannel):
            async def send(
                self, events: tuple[ghark.models.ActivityEvent, ...]
            ) -> None:
                sent.append(events)

        poller = ghark.watcher.PullRequestPoller(
            github=BatchGitHub(),  # type: ignore[arg-type]
            state=state,
            channel=RecordingChannel(),
            claude_session="s1",
            interval=30,
            batch_window=0.01,
        )
        await poller.poll()

        self.assertEqual(
            polled_batches,
            [
                [pr_active, pr_quiet, pr_merged],
                [pr_active],
            ],
        )
        self.assertIsNone(state.watch(pr_merged))
        self.assertEqual(len(sent), 1)
        self.assertEqual(
            [(event.pr, event.summary) for event in sent[0]],
            [
                (pr_active, "Pass 1 note."),
                (pr_merged, "Pull request merged"),
                (pr_active, "Pass 2 note."),
            ],
        )
        self.assertEqual(
            json.loads(self.flag.read_text()),
            {
                "version": ghark.wake.FLAG_VERSION,
                "lease_pid": os.getpid(),
                "triggers": {
                    "review": ["owner/repo#1"],
                    "merged": ["owner/repo#3"],
                },
            },
        )

    async def test_rate_limit_backoff_caps_retry_after_logs_warning_and_skips_followup(
        self,
    ) -> None:
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        pr_active = ghark.models.PullRequestRef("owner", "repo", 1)
        pr_limited = ghark.models.PullRequestRef("owner", "repo", 2)
        state = ghark.session.SessionState(reviewers=frozenset({"reviewer"}))
        for pr in (pr_active, pr_limited):
            state.subscribe(
                ghark.models.WatchState.initial(pr, _snapshot(), "c0", cursor)
            )

        calls = 0
        retry_values = iter([90.0, 10_000.0])

        class RateLimitedGitHub:
            async def viewer_login(self) -> str:
                return "reviewer"

            async def observations(
                self, watches: list[ghark.models.WatchState]
            ) -> dict[ghark.models.PullRequestRef, ghark.models.PollResult | Exception]:
                nonlocal calls
                calls += 1
                retry_after = next(retry_values)
                return {
                    pr_active: ghark.models.PollResult(
                        _snapshot(),
                        f"c{calls}",
                        cursor,
                        (
                            ghark.models.CommentDetail(
                                actor="reviewer",
                                body="Got through before limit.",
                            ),
                        ),
                        (),
                    ),
                    pr_limited: ghark.gh.GitHubError(
                        "429 Too Many Requests",
                        retry_after=retry_after,
                        transient=True,
                        rate_limited=True,
                    ),
                }

        sent: list[tuple[ghark.models.ActivityEvent, ...]] = []

        class RecordingChannel(ghark.channel.ClaudeChannel):
            async def send(
                self, events: tuple[ghark.models.ActivityEvent, ...]
            ) -> None:
                sent.append(events)

        poller = ghark.watcher.PullRequestPoller(
            github=RateLimitedGitHub(),  # type: ignore[arg-type]
            state=state,
            channel=RecordingChannel(),
            claude_session="s1",
            interval=30,
            batch_window=0.05,
        )

        with (
            unittest.mock.patch(
                "ghark.watcher.random.uniform", side_effect=lambda lo, hi: (lo + hi) / 2
            ),
            self.assertLogs("ghark", "WARNING") as logs,
        ):
            delay_first = await poller.poll()
            delay_capped = await poller.poll()

        # batch_window follow-up was skipped on both polls (1 observations call each).
        self.assertEqual(calls, 2)
        # 90.0 + midpoint of [0.0, 5.0] = 92.5; 10_000.0 capped at 3_600.0.
        self.assertEqual(delay_first, 92.5)
        self.assertEqual(delay_capped, ghark.watcher._MAX_RATE_LIMIT_SECONDS)
        # Active PR's event was still delivered and flagged.
        self.assertEqual(len(sent), 2)
        self.assertEqual(
            json.loads(self.flag.read_text()),
            {
                "version": ghark.wake.FLAG_VERSION,
                "lease_pid": os.getpid(),
                "triggers": {"review": ["owner/repo#1"]},
            },
        )
        warnings = [line for line in logs.output if "WARNING:" in line]
        self.assertEqual(len(warnings), 2)
        self.assertIn("92.5s", warnings[0])
        self.assertIn("3600.0s", warnings[1])

    async def test_consecutive_transient_failures_back_off_exponentially_and_reset(
        self,
    ) -> None:
        state = self.subscribed_state()
        fail = True

        class FlakyGitHub(_SingleObservationGitHub):
            async def observation(
                self, watch: ghark.models.WatchState
            ) -> ghark.models.PollResult:
                if fail:
                    raise ghark.gh.GitHubError("502 Bad Gateway", transient=True)
                cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
                return ghark.models.PollResult(_snapshot(), "c1", cursor, (), ())

        poller = ghark.watcher.PullRequestPoller(
            github=FlakyGitHub(),  # type: ignore[arg-type]
            state=state,
            channel=ghark.channel.ClaudeChannel(),
            claude_session="s1",
            interval=30,
            batch_window=0,
            max_backoff=300.0,
        )

        with (
            unittest.mock.patch("ghark.watcher.random.uniform", return_value=1.0),
            self.assertLogs("ghark", "WARNING") as logs,
        ):
            delays = [await poller.poll() for _ in range(5)]

        self.assertEqual(delays, [60.0, 120.0, 240.0, 300.0, 300.0])
        warnings = [line for line in logs.output if "WARNING:" in line]
        self.assertEqual(len(warnings), 5)
        self.assertIn("60.0s", warnings[0])
        self.assertIn("300.0s", warnings[3])

        # Jitter stays clamped within [interval, max_backoff].
        with (
            unittest.mock.patch("ghark.watcher.random.uniform", return_value=1.25),
            self.assertLogs("ghark", "WARNING"),
        ):
            self.assertEqual(await poller.poll(), 300.0)

        # Next successful poll resets backoff back to interval and resets counter.
        fail = False
        self.assertEqual(await poller.poll(), 30.0)

        fail = True
        with (
            unittest.mock.patch("ghark.watcher.random.uniform", return_value=0.75),
            self.assertLogs("ghark", "WARNING"),
        ):
            # 1st failure after reset: base = 60.0, jitter * 0.75 = 45.0.
            self.assertEqual(await poller.poll(), 45.0)

    async def test_single_pr_404_while_another_succeeds_does_not_back_off(
        self,
    ) -> None:
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        pr_ok = ghark.models.PullRequestRef("owner", "repo", 1)
        pr_missing = ghark.models.PullRequestRef("owner", "repo", 2)
        state = ghark.session.SessionState(reviewers=frozenset({"reviewer"}))
        for pr in (pr_ok, pr_missing):
            state.subscribe(
                ghark.models.WatchState.initial(pr, _snapshot(), "c0", cursor)
            )

        class Partial404GitHub:
            async def viewer_login(self) -> str:
                return "reviewer"

            async def observations(
                self, watches: list[ghark.models.WatchState]
            ) -> dict[ghark.models.PullRequestRef, ghark.models.PollResult | Exception]:
                return {
                    pr_ok: ghark.models.PollResult(_snapshot(), "c0", cursor, (), ()),
                    pr_missing: ghark.gh.GitHubError("404 Not Found", transient=False),
                }

        poller = ghark.watcher.PullRequestPoller(
            github=Partial404GitHub(),  # type: ignore[arg-type]
            state=state,
            channel=ghark.channel.ClaudeChannel(),
            claude_session="s1",
            interval=30,
            batch_window=0,
        )

        with self.assertLogs("ghark", "ERROR") as logs:
            delay = await poller.poll()

        self.assertEqual(delay, 30)
        self.assertFalse(any("WARNING:" in line for line in logs.output))

    async def test_run_sleeps_for_delay_returned_by_poll(self) -> None:
        state = self.subscribed_state()
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        outcomes = iter(
            [
                ghark.gh.GitHubError(
                    "429 Too Many Requests",
                    retry_after=90.0,
                    transient=True,
                    rate_limited=True,
                ),
                ghark.models.PollResult(_snapshot(), "c1", cursor, (), ()),
            ]
        )

        poll_count = 0

        class StepGitHub(_SingleObservationGitHub):
            async def observation(
                self, watch: ghark.models.WatchState
            ) -> ghark.models.PollResult:
                nonlocal poll_count
                poll_count += 1
                outcome = next(outcomes)
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome

        poller = ghark.watcher.PullRequestPoller(
            github=StepGitHub(),  # type: ignore[arg-type]
            state=state,
            channel=ghark.channel.ClaudeChannel(),
            claude_session="s1",
            interval=30,
            batch_window=0,
        )
        recorded_sleeps: list[float] = []
        now = 1_000.0

        class _StopLoop(Exception):
            pass

        @contextlib.contextmanager
        def fake_move_on_after(seconds: float) -> Any:
            nonlocal now
            recorded_sleeps.append(seconds)
            if len(recorded_sleeps) >= 2:
                raise _StopLoop
            now += seconds
            scope = anyio.CancelScope()
            scope.cancel()
            with scope:
                yield scope

        with (
            unittest.mock.patch("ghark.watcher._now", side_effect=lambda: now),
            unittest.mock.patch(
                "ghark.watcher.anyio.move_on_after", side_effect=fake_move_on_after
            ),
            unittest.mock.patch("ghark.watcher.random.uniform", return_value=2.0),
            self.assertLogs("ghark", "WARNING"),
            self.assertRaises(_StopLoop),
        ):
            await poller.run()

        self.assertEqual(poll_count, 2)
        self.assertEqual(recorded_sleeps, [92.0, 30.0])

    async def test_run_initial_delay_depends_on_existing_subscriptions(
        self,
    ) -> None:
        class _StopLoop(Exception):
            pass

        for subscribed, expected_polls_before_wait in ((False, 0), (True, 1)):
            with self.subTest(subscribed=subscribed):
                state = (
                    self.subscribed_state()
                    if subscribed
                    else ghark.session.SessionState()
                )
                polls_before_wait = 0

                class CountingGitHub(_QuietGitHub):
                    async def observation(
                        self, watch: ghark.models.WatchState
                    ) -> ghark.models.PollResult:
                        nonlocal polls_before_wait
                        polls_before_wait += 1
                        return await super().observation(watch)

                poller = ghark.watcher.PullRequestPoller(
                    github=CountingGitHub(),  # type: ignore[arg-type]
                    state=state,
                    channel=ghark.channel.ClaudeChannel(),
                    claude_session=None,
                    interval=30,
                    batch_window=0,
                )
                delays: list[float] = []

                @contextlib.contextmanager
                def fake_move_on_after(
                    seconds: float, sink: list[float] = delays
                ) -> Any:
                    sink.append(seconds)
                    raise _StopLoop

                with (
                    unittest.mock.patch("ghark.watcher._now", return_value=1_000.0),
                    unittest.mock.patch(
                        "ghark.watcher.anyio.move_on_after",
                        side_effect=fake_move_on_after,
                    ),
                    self.assertRaises(_StopLoop),
                ):
                    await poller.run()

                self.assertEqual(polls_before_wait, expected_polls_before_wait)
                self.assertEqual(delays, [30.0])

    async def test_poller_resolves_default_reviewer_and_backs_off_on_failure(
        self,
    ) -> None:
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        state = ghark.session.SessionState()
        state.subscribe(ghark.models.WatchState.initial(pr, _snapshot(), "c0", cursor))

        fail_viewer = True
        observation_calls = 0

        class LazyViewerGitHub(_SingleObservationGitHub):
            async def viewer_login(self) -> str:
                if fail_viewer:
                    raise ghark.gh.GitHubError(
                        "429 Too Many Requests",
                        retry_after=60.0,
                        transient=True,
                        rate_limited=True,
                    )
                return "Reviewer"

            async def observation(
                self, watch: ghark.models.WatchState
            ) -> ghark.models.PollResult:
                nonlocal observation_calls
                observation_calls += 1
                return ghark.models.PollResult(
                    _snapshot(),
                    "c1",
                    cursor + datetime.timedelta(seconds=30),
                    (
                        ghark.models.CommentDetail(
                            actor="reviewer",
                            body="Please fix this.",
                        ),
                    ),
                    (),
                )

        poller = ghark.watcher.PullRequestPoller(
            github=LazyViewerGitHub(),  # type: ignore[arg-type]
            state=state,
            channel=ghark.channel.ClaudeChannel(),
            claude_session="s1",
            interval=30,
            batch_window=0,
        )

        # First poll: viewer_login() fails -> backs off, does NOT poll or misclassify.
        with (
            unittest.mock.patch("ghark.watcher.random.uniform", return_value=1.0),
            self.assertLogs("ghark", "WARNING"),
        ):
            delay = await poller.poll()
        self.assertEqual(delay, 61.0)
        self.assertEqual(observation_calls, 0)
        self.assertEqual(state.reviewers, frozenset())
        self.assertFalse(self.flag.exists())

        # Second poll: viewer_login() succeeds -> comment is actionable and flagged.
        fail_viewer = False
        next_delay = await poller.poll()
        self.assertEqual(next_delay, 30)
        self.assertEqual(observation_calls, 1)
        self.assertEqual(state.reviewers, frozenset({"reviewer"}))
        self.assertTrue(self.flag.exists())
        events = state.flush_pending().events
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0].actionable)

    async def test_secondary_rate_limit_no_retry_after_backs_off_skips_followup(
        self,
    ) -> None:
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        pr_ok = ghark.models.PullRequestRef("owner", "repo", 1)
        pr_limited = ghark.models.PullRequestRef("owner", "repo", 2)
        state = ghark.session.SessionState(reviewers=frozenset({"reviewer"}))
        for pr in (pr_ok, pr_limited):
            state.subscribe(
                ghark.models.WatchState.initial(pr, _snapshot(), "c0", cursor)
            )

        calls = 0

        class SecondaryLimitGitHub:
            async def viewer_login(self) -> str:
                return "reviewer"

            async def observations(
                self, watches: Sequence[ghark.models.WatchState]
            ) -> dict[ghark.models.PullRequestRef, ghark.models.PollResult | Exception]:
                nonlocal calls
                calls += 1
                return {
                    pr_ok: ghark.models.PollResult(
                        _snapshot(),
                        "c1",
                        cursor,
                        (
                            ghark.models.CommentDetail(
                                actor="reviewer",
                                body="Allowed comment.",
                            ),
                        ),
                        (),
                    ),
                    pr_limited: ghark.gh.GitHubError(
                        "403 Forbidden",
                        retry_after=None,
                        transient=True,
                        rate_limited=True,
                    ),
                }

        poller = ghark.watcher.PullRequestPoller(
            github=SecondaryLimitGitHub(),  # type: ignore[arg-type]
            state=state,
            channel=ghark.channel.ClaudeChannel(),
            claude_session="s1",
            interval=30,
            batch_window=0.05,
        )
        with (
            unittest.mock.patch("ghark.watcher.random.uniform", return_value=1.0),
            self.assertLogs("ghark", "WARNING") as logs,
        ):
            delay = await poller.poll()

        self.assertEqual(calls, 1)
        self.assertEqual(delay, 60.0)
        warnings = [line for line in logs.output if "WARNING:" in line]
        self.assertEqual(len(warnings), 1)
        self.assertIn("GitHub rate limit reached", warnings[0])

    async def test_503_with_retry_after_logs_requested_backoff_not_rate_limit(
        self,
    ) -> None:
        state = self.subscribed_state()

        class RetryAfter503GitHub(_SingleObservationGitHub):
            async def observation(
                self, watch: ghark.models.WatchState
            ) -> ghark.models.PollResult:
                raise ghark.gh.GitHubError(
                    "503 Service Unavailable",
                    retry_after=45.0,
                    transient=True,
                    rate_limited=False,
                )

        poller = ghark.watcher.PullRequestPoller(
            github=RetryAfter503GitHub(),  # type: ignore[arg-type]
            state=state,
            channel=ghark.channel.ClaudeChannel(),
            claude_session="s1",
            interval=30,
            batch_window=0.05,
        )
        with (
            unittest.mock.patch("ghark.watcher.random.uniform", return_value=0.0),
            self.assertLogs("ghark", "WARNING") as logs,
        ):
            delay = await poller.poll()

        self.assertEqual(delay, 45.0)
        warnings = [line for line in logs.output if "WARNING:" in line]
        self.assertEqual(len(warnings), 1)
        self.assertIn("GitHub requested backoff", warnings[0])
        self.assertNotIn("rate limit", warnings[0].lower())

    async def test_pass2_followup_transient_outage_triggers_backoff(self) -> None:
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        state = self.subscribed_state()
        call_count = 0

        class Pass2FailsGitHub(_SingleObservationGitHub):
            async def observation(
                self, watch: ghark.models.WatchState
            ) -> ghark.models.PollResult:
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    return ghark.models.PollResult(
                        _snapshot(),
                        "c1",
                        cursor,
                        (
                            ghark.models.CommentDetail(
                                actor="reviewer",
                                body="First pass comment.",
                            ),
                        ),
                        (),
                    )
                raise ghark.gh.GitHubError("502 Bad Gateway", transient=True)

        poller = ghark.watcher.PullRequestPoller(
            github=Pass2FailsGitHub(),  # type: ignore[arg-type]
            state=state,
            channel=ghark.channel.ClaudeChannel(),
            claude_session="s1",
            interval=30,
            batch_window=0.01,
        )
        with (
            unittest.mock.patch("ghark.watcher.random.uniform", return_value=1.0),
            self.assertLogs("ghark", "WARNING") as logs,
        ):
            delay = await poller.poll()

        self.assertEqual(call_count, 2)
        self.assertEqual(delay, 60.0)
        warnings = [line for line in logs.output if "WARNING:" in line]
        self.assertEqual(len(warnings), 1)
        self.assertIn("GitHub poll failed transiently", warnings[0])

    async def test_shared_chunk_exception_logs_once_for_all_affected_prs(self) -> None:
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        prs = [ghark.models.PullRequestRef("owner", "repo", n) for n in (1, 2, 3)]
        state = ghark.session.SessionState(reviewers=frozenset({"reviewer"}))
        for pr in prs:
            state.subscribe(
                ghark.models.WatchState.initial(pr, _snapshot(), "c0", cursor)
            )

        shared_err = ghark.gh.GitHubError("502 Bad Gateway", transient=True)

        class SharedErrorGitHub:
            async def viewer_login(self) -> str:
                return "reviewer"

            async def observations(
                self, watches: Sequence[ghark.models.WatchState]
            ) -> dict[ghark.models.PullRequestRef, ghark.models.PollResult | Exception]:
                return {watch.pr: shared_err for watch in watches}

        poller = ghark.watcher.PullRequestPoller(
            github=SharedErrorGitHub(),  # type: ignore[arg-type]
            state=state,
            channel=ghark.channel.ClaudeChannel(),
            claude_session=None,
            interval=30,
            batch_window=0,
        )
        with self.assertLogs("ghark", "ERROR") as logs:
            await poller.poll()

        errors = [line for line in logs.output if "ERROR:" in line]
        self.assertEqual(len(errors), 1)
        for pr in prs:
            self.assertIn(str(pr), errors[0])


class ClaudeChannelTests(unittest.IsolatedAsyncioTestCase):
    async def test_send_writes_channel_notification(self) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        event = ghark.models.ActivityEvent(
            pr,
            _snapshot(),
            ghark.models.ReviewDetail(
                actor="alice", state=ghark.models.ReviewState.APPROVED
            ),
        )
        client_send, server_read = anyio.create_memory_object_stream[
            SessionMessage | Exception
        ](1)
        server_write, client_read = anyio.create_memory_object_stream[SessionMessage](1)
        options = InitializationOptions(
            server_name="ghark",
            server_version="0.1.0",
            capabilities=ServerCapabilities(),
        )
        channel = ghark.channel.ClaudeChannel()
        async with (
            client_send,
            server_read,
            server_write,
            client_read,
            ServerSession(server_read, server_write, options) as session,
        ):
            channel.attach(session)
            with self.assertNoLogs("ghark"):
                await channel.send((event,))
            sent = client_read.receive_nowait().message.root

        self.assertEqual(sent.method, "notifications/claude/channel")
        self.assertEqual(
            sent.params["meta"],
            {"repo": "owner/repo", "number": "12", "event_count": "1"},
        )
        self.assertIn("review: APPROVED (by alice)", sent.params["content"])

    async def test_list_tools_attaches_channel_for_discovered_subscriptions(
        self,
    ) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        event = ghark.models.ActivityEvent(
            pr,
            _snapshot(),
            ghark.models.CommentDetail(actor="reviewer", body="Hi"),
        )
        channel = ghark.channel.ClaudeChannel()
        github = await _mock_client(lambda _: httpx.Response(200, json={"data": {}}))
        self.addAsyncCleanup(github.close)
        server = ghark.server.create_server(
            state=ghark.session.SessionState(),
            github=github,
            channel=channel,
            settings=ghark.config.Settings(
                github_token="test-token", poll_interval=3600, discover=False
            ),
            claude_session=None,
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
                        JSONRPCRequest(jsonrpc="2.0", id=2, method="tools/list")
                    )
                )
            )
            await server_to_client_read.receive()
            with self.assertNoLogs("ghark"):
                await channel.send((event,))
            sent = (await server_to_client_read.receive()).message.root
            await client_to_server_send.aclose()

        self.assertEqual(sent.method, "notifications/claude/channel")
        self.assertIn("comment: Hi (by reviewer)", sent.params["content"])

        # Invoking the handler outside a request context must not raise.
        result = await server.request_handlers[ListToolsRequest](ListToolsRequest())
        self.assertEqual(len(result.root.tools), 6)

    async def test_ping_attaches_channel_before_any_tool_request(self) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        event = ghark.models.ActivityEvent(
            pr,
            _snapshot(),
            ghark.models.CommentDetail(actor="reviewer", body="Pinged"),
        )
        channel = ghark.channel.ClaudeChannel()
        github = await _mock_client(lambda _: httpx.Response(200, json={"data": {}}))
        self.addAsyncCleanup(github.close)
        server = ghark.server.create_server(
            state=ghark.session.SessionState(),
            github=github,
            channel=channel,
            settings=ghark.config.Settings(
                github_token="test-token", poll_interval=3600, discover=False
            ),
            claude_session=None,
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
                    JSONRPCMessage(JSONRPCRequest(jsonrpc="2.0", id=2, method="ping"))
                )
            )
            await server_to_client_read.receive()
            with self.assertNoLogs("ghark"):
                await channel.send((event,))
            sent = (await server_to_client_read.receive()).message.root
            await client_to_server_send.aclose()

        self.assertEqual(sent.method, "notifications/claude/channel")
        self.assertIn("comment: Pinged (by reviewer)", sent.params["content"])

        # Invoking PingRequest outside a request context must not raise.
        await server.request_handlers[PingRequest](PingRequest())
