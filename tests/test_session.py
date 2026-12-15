"""Tests for SessionState transitions, wake triggers, and per-PR watch policies."""

import dataclasses
import datetime
import json
import os
import pathlib
import tempfile
import unittest
import unittest.mock
from typing import get_type_hints

from _helpers import (
    _SingleObservationGitHub,
    _snapshot,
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


class SessionStateTests(unittest.TestCase):
    def test_record_and_flush_activity(self) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        snapshot = _snapshot()
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        state = ghark.session.SessionState()
        state.subscribe(
            ghark.models.WatchState.initial(pr, snapshot, "start", cursor),
        )
        watch = state.watch(pr)
        self.assertIsNotNone(watch)
        result = ghark.models.PollResult(
            snapshot=snapshot,
            timeline_cursor="next",
            review_cursor=cursor + datetime.timedelta(seconds=30),
            timeline_entries=(
                ghark.models.ReviewDetail(state=ghark.models.ReviewState.APPROVED),
            ),
            review_comments=(),
        )

        events = state.record_poll(watch, result)
        pending = state.flush_pending()

        self.assertEqual(len(events), 1)
        self.assertEqual(pending.events, events)
        self.assertEqual(pending.dropped_events, 0)
        self.assertEqual(state.flush_pending().events, ())

    def test_subscriptions_and_committed_watches_use_canonical_sort_order(self) -> None:
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        state = ghark.session.SessionState()
        for pr in (
            ghark.models.PullRequestRef("Owner", "repo", 10),
            ghark.models.PullRequestRef("owner", "Repo", 2),
            ghark.models.PullRequestRef("alpha", "repo", 1),
        ):
            state.subscribe(
                ghark.models.WatchState.initial(pr, _snapshot(), None, cursor)
            )

        expected = ["alpha/repo#1", "owner/Repo#2", "Owner/repo#10"]
        self.assertEqual([str(w.pr) for w in state.subscriptions()], expected)
        self.assertEqual([str(w.pr) for w in state.committed_watches()], expected)

    def test_ignores_result_after_unsubscribe(self) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        snapshot = _snapshot()
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        state = ghark.session.SessionState()
        state.subscribe(ghark.models.WatchState.initial(pr, snapshot, None, cursor))
        watch = state.watch(pr)
        state.unsubscribe(pr)
        result = ghark.models.PollResult(
            snapshot=snapshot,
            timeline_cursor=None,
            review_cursor=cursor,
            timeline_entries=(
                ghark.models.ReviewDetail(state=ghark.models.ReviewState.APPROVED),
            ),
            review_comments=(),
        )

        self.assertEqual(state.record_poll(watch, result), ())
        self.assertEqual(state.flush_pending().events, ())

    def test_edited_review_comment_is_not_reported_again(self) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        snapshot = _snapshot()
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        state = ghark.session.SessionState()
        state.subscribe(ghark.models.WatchState.initial(pr, snapshot, None, cursor))
        first = ghark.models.ObservedReviewComment(
            ghark.models.ThreadCommentDetail(
                comment_id=1, body="Rename this.", actor="alice"
            ),
            created_at=cursor + datetime.timedelta(seconds=10),
        )
        second = ghark.models.ObservedReviewComment(
            ghark.models.ThreadCommentDetail(
                comment_id=2, body="And this.", actor="bob"
            ),
            created_at=cursor + datetime.timedelta(seconds=70),
        )

        def poll(
            seconds: int, *comments: ghark.models.ObservedReviewComment
        ) -> tuple[ghark.models.ActivityEvent, ...]:
            watch = state.watch(pr)
            assert watch is not None
            result = ghark.models.PollResult(
                snapshot=snapshot,
                timeline_cursor=None,
                review_cursor=cursor + datetime.timedelta(seconds=seconds),
                timeline_entries=(),
                review_comments=comments,
            )
            return state.record_poll(watch, result)

        reported = poll(30, first)
        self.assertEqual(poll(60), ())
        # GitHub's since filter returns the edited comment again.
        repeated = poll(90, first, second)

        self.assertEqual([event.actor for event in reported], ["alice"])
        self.assertEqual([event.actor for event in repeated], ["bob"])

    def test_comment_from_review_pending_at_subscription_is_reported(self) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        snapshot = _snapshot()
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        state = ghark.session.SessionState()
        state.subscribe(
            ghark.models.WatchState.initial(
                pr, snapshot, None, cursor, pending_review_ids=frozenset({50})
            ),
        )
        watch = state.watch(pr)
        assert watch is not None
        before = cursor - datetime.timedelta(seconds=10)
        result = ghark.models.PollResult(
            snapshot=snapshot,
            timeline_cursor=None,
            review_cursor=cursor + datetime.timedelta(seconds=30),
            timeline_entries=(),
            review_comments=(
                # Drafted in a review that was pending at subscription.
                ghark.models.ObservedReviewComment(
                    ghark.models.ThreadCommentDetail(
                        comment_id=1,
                        body="Drafted.",
                        actor="alice",
                        review_id=50,
                    ),
                    created_at=before,
                ),
                # An edit to a comment from a review submitted earlier.
                ghark.models.ObservedReviewComment(
                    ghark.models.ThreadCommentDetail(
                        comment_id=2,
                        body="Edited.",
                        actor="alice",
                        review_id=40,
                    ),
                    created_at=before,
                ),
            ),
        )

        events = state.record_poll(watch, result)

        self.assertEqual([event.summary for event in events], ["Drafted."])
        updated_watch = state.watch(pr)
        assert updated_watch is not None
        self.assertEqual(updated_watch.cursors.pending_review_ids, frozenset({50}))

    def test_apply_poll_tracks_updated_at_and_preserves_pending_reviews(
        self,
    ) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        snapshot = _snapshot()
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        watch = ghark.models.WatchState.initial(
            pr,
            snapshot,
            "c0",
            cursor,
            pending_review_ids=frozenset({50, 60}),
            updated_at="2026-01-01T00:00:00Z",
        )
        self.assertEqual(watch.cursors.updated_at, "2026-01-01T00:00:00Z")

        after_first, _ = watch.apply_poll(
            ghark.models.PollResult(
                snapshot=snapshot,
                timeline_cursor="c1",
                review_cursor=cursor + datetime.timedelta(seconds=10),
                timeline_entries=(
                    ghark.models.ReviewDetail(
                        actor="reviewer",
                        state=ghark.models.ReviewState.COMMENTED,
                        review_id=50,
                    ),
                ),
                review_comments=(
                    ghark.models.ObservedReviewComment(
                        ghark.models.ThreadCommentDetail(
                            comment_id=1,
                            body="Inline comment.",
                            actor="reviewer",
                            review_id=60,
                        ),
                        created_at=cursor,
                    ),
                ),
                updated_at="2026-01-01T00:01:00Z",
            ),
            frozenset(),
        )
        self.assertEqual(after_first.cursors.pending_review_ids, frozenset({50, 60}))
        self.assertEqual(after_first.cursors.updated_at, "2026-01-01T00:01:00Z")

        # Empty result.updated_at preserves previous updated_at.
        after_second, _ = after_first.apply_poll(
            ghark.models.PollResult(
                snapshot=snapshot,
                timeline_cursor="c1",
                review_cursor=after_first.cursors.review,
                timeline_entries=(),
                review_comments=(),
                updated_at="",
            ),
            frozenset(),
        )
        self.assertEqual(after_second.cursors.updated_at, "2026-01-01T00:01:00Z")
        self.assertEqual(after_second.cursors.pending_review_ids, frozenset({50, 60}))

    def test_transient_unknown_mergeability_preserves_last_known_state(self) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        clean = _snapshot()
        unknown = dataclasses.replace(
            clean,
            mergeable=ghark.models.Mergeability.UNKNOWN,
            merge_state=ghark.models.MergeState.UNKNOWN,
        )
        conflicting = dataclasses.replace(
            clean,
            mergeable=ghark.models.Mergeability.CONFLICTING,
            merge_state=ghark.models.MergeState.DIRTY,
        )
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        state = ghark.session.SessionState()
        state.subscribe(ghark.models.WatchState.initial(pr, clean, None, cursor))

        def poll(
            seconds: int, snapshot: ghark.models.PullRequestSnapshot
        ) -> tuple[ghark.models.ActivityEvent, ...]:
            watch = state.watch(pr)
            assert watch is not None
            return state.record_poll(
                watch,
                ghark.models.PollResult(
                    snapshot=snapshot,
                    timeline_cursor=None,
                    review_cursor=cursor + datetime.timedelta(seconds=seconds),
                    timeline_entries=(),
                    review_comments=(),
                ),
            )

        # (MERGEABLE, CLEAN) -> (UNKNOWN, UNKNOWN) -> (MERGEABLE, CLEAN) emits nothing.
        self.assertEqual(poll(30, unknown), ())
        watch = state.watch(pr)
        assert watch is not None
        self.assertEqual(watch.snapshot.mergeable, ghark.models.Mergeability.MERGEABLE)
        self.assertEqual(watch.snapshot.merge_state, ghark.models.MergeState.CLEAN)
        self.assertEqual(poll(60, clean), ())

        # (MERGEABLE, CLEAN) -> (UNKNOWN, UNKNOWN) -> (CONFLICTING, DIRTY) emits once.
        self.assertEqual(poll(90, unknown), ())
        events = poll(120, conflicting)
        self.assertEqual(
            [(event.kind, event.summary) for event in events],
            [
                (
                    ghark.models.ActivityKind.MERGEABILITY,
                    "Merge state: CONFLICTING, DIRTY",
                )
            ],
        )

    def test_partial_unknown_mergeability_emits_no_spurious_events(self) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        blocked = dataclasses.replace(
            _snapshot(),
            mergeable=ghark.models.Mergeability.MERGEABLE,
            merge_state=ghark.models.MergeState.BLOCKED,
        )
        partial_unknown = dataclasses.replace(
            blocked,
            mergeable=ghark.models.Mergeability.UNKNOWN,
        )
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        state = ghark.session.SessionState()
        state.subscribe(ghark.models.WatchState.initial(pr, blocked, None, cursor))

        def poll(
            seconds: int, snapshot: ghark.models.PullRequestSnapshot
        ) -> tuple[ghark.models.ActivityEvent, ...]:
            watch = state.watch(pr)
            assert watch is not None
            return state.record_poll(
                watch,
                ghark.models.PollResult(
                    snapshot=snapshot,
                    timeline_cursor=None,
                    review_cursor=cursor + datetime.timedelta(seconds=seconds),
                    timeline_entries=(),
                    review_comments=(),
                ),
            )

        # (MERGEABLE, BLOCKED) -> (UNKNOWN, BLOCKED) -> (MERGEABLE, BLOCKED) is quiet.
        self.assertEqual(poll(30, partial_unknown), ())
        watch = state.watch(pr)
        assert watch is not None
        self.assertEqual(watch.snapshot.mergeable, ghark.models.Mergeability.MERGEABLE)
        self.assertEqual(watch.snapshot.merge_state, ghark.models.MergeState.BLOCKED)
        self.assertEqual(poll(60, blocked), ())

    def test_transient_unknown_checks_preserves_last_known_state(self) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        passing = _snapshot()
        unknown = dataclasses.replace(passing, checks=ghark.models.CheckState.UNKNOWN)
        failures_a = (
            ghark.models.CheckFailure(
                "unit-tests", "FAILURE", "https://github.com/owner/repo/actions/runs/1"
            ),
        )
        failures_b = (
            ghark.models.CheckFailure(
                "lint", "FAILURE", "https://github.com/owner/repo/actions/runs/2"
            ),
        )
        failures_c = (
            ghark.models.CheckFailure(
                "typecheck", "FAILURE", "https://github.com/owner/repo/actions/runs/3"
            ),
        )
        failing_a = dataclasses.replace(
            passing,
            checks=ghark.models.CheckState.FAILURE,
        )
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        state = ghark.session.SessionState()
        state.subscribe(ghark.models.WatchState.initial(pr, passing, None, cursor))

        def poll(
            seconds: int,
            snapshot: ghark.models.PullRequestSnapshot,
            timeline: tuple[ghark.models.TimelineDetail, ...] = (),
            failed_checks: tuple[ghark.models.CheckFailure, ...] = (),
        ) -> tuple[ghark.models.ActivityEvent, ...]:
            watch = state.watch(pr)
            assert watch is not None
            return state.record_poll(
                watch,
                ghark.models.PollResult(
                    snapshot=snapshot,
                    timeline_cursor=None,
                    review_cursor=cursor + datetime.timedelta(seconds=seconds),
                    timeline_entries=timeline,
                    review_comments=(),
                    failed_checks=failed_checks,
                ),
            )

        # SUCCESS -> UNKNOWN -> SUCCESS emits zero CHECKS events.
        self.assertEqual(poll(30, unknown), ())
        watch = state.watch(pr)
        assert watch is not None
        self.assertEqual(watch.snapshot.checks, ghark.models.CheckState.SUCCESS)
        self.assertEqual(poll(60, passing), ())

        # SUCCESS -> UNKNOWN -> FAILURE emits Checks: SUCCESS -> FAILURE with details.
        self.assertEqual(poll(90, unknown), ())
        events = poll(120, failing_a, failed_checks=failures_a)
        self.assertEqual(
            [(event.kind, event.summary, event.detail) for event in events],
            [
                (
                    ghark.models.ActivityKind.CHECKS,
                    "Checks: SUCCESS → FAILURE",
                    ghark.models.ChecksDetail(
                        ghark.models.CheckState.SUCCESS,
                        ghark.models.CheckState.FAILURE,
                        failed_checks=failures_a,
                    ),
                )
            ],
        )

        # Same head_oid preserves FAILURE across UNKNOWN and avoids re-emitting.
        self.assertEqual(poll(150, unknown), ())
        watch = state.watch(pr)
        assert watch is not None
        self.assertEqual(watch.snapshot.checks, ghark.models.CheckState.FAILURE)
        self.assertEqual(poll(165, failing_a), ())

        # FAILURE (commit A) -> UNKNOWN (commit B) -> FAILURE (commit B) emits CHECKS
        # with commit B's failed_checks instead of smearing commit A's FAILURE.
        commit_b_unknown = dataclasses.replace(unknown, head_oid="commit-b")
        commit_b_events = poll(
            180,
            commit_b_unknown,
            timeline=(ghark.models.CommitDetail("Commit B", "alice"),),
        )
        self.assertEqual(
            [event.kind for event in commit_b_events],
            [ghark.models.ActivityKind.COMMIT],
        )
        watch = state.watch(pr)
        assert watch is not None
        self.assertEqual(watch.snapshot.checks, ghark.models.CheckState.UNKNOWN)

        commit_b_failing = dataclasses.replace(
            commit_b_unknown, checks=ghark.models.CheckState.FAILURE
        )
        b_fail_events = poll(210, commit_b_failing, failed_checks=failures_b)
        self.assertEqual(
            [(event.kind, event.summary, event.detail) for event in b_fail_events],
            [
                (
                    ghark.models.ActivityKind.CHECKS,
                    "Checks: UNKNOWN → FAILURE",
                    ghark.models.ChecksDetail(
                        ghark.models.CheckState.UNKNOWN,
                        ghark.models.CheckState.FAILURE,
                        failed_checks=failures_b,
                    ),
                )
            ],
        )

        # FAILURE (commit B) -> FAILURE (commit C directly) still emits CHECKS.
        commit_c_failing = dataclasses.replace(commit_b_failing, head_oid="commit-c")
        c_fail_events = poll(
            240,
            commit_c_failing,
            timeline=(ghark.models.CommitDetail("Commit C", "alice"),),
            failed_checks=failures_c,
        )
        self.assertEqual(
            [(event.kind, event.summary, event.detail) for event in c_fail_events],
            [
                (
                    ghark.models.ActivityKind.COMMIT,
                    "Commit C",
                    ghark.models.CommitDetail("Commit C", "alice"),
                ),
                (
                    ghark.models.ActivityKind.CHECKS,
                    "Checks: FAILURE → FAILURE",
                    ghark.models.ChecksDetail(
                        ghark.models.CheckState.FAILURE,
                        ghark.models.CheckState.FAILURE,
                        failed_checks=failures_c,
                    ),
                ),
            ],
        )


class WakeTriggerTests(unittest.IsolatedAsyncioTestCase):
    def test_parse_wake_triggers_defaults_explicit_deltas_and_errors(self) -> None:
        wt = ghark.models.WakeTrigger
        defaults = ghark.models.DEFAULT_WAKE_TRIGGERS

        self.assertEqual(ghark.models.parse_wake_triggers(""), defaults)
        self.assertEqual(ghark.models.parse_wake_triggers("   "), defaults)
        self.assertEqual(ghark.models.parse_wake_triggers([]), defaults)
        custom_base = frozenset({wt.REVIEW})
        self.assertEqual(
            ghark.models.parse_wake_triggers("", base=custom_base), custom_base
        )

        self.assertEqual(ghark.models.parse_wake_triggers("none"), frozenset())
        self.assertEqual(ghark.models.parse_wake_triggers("  NONE  "), frozenset())
        self.assertEqual(ghark.models.parse_wake_triggers("none,none"), frozenset())
        self.assertEqual(ghark.models.parse_wake_triggers(["none"]), frozenset())

        self.assertEqual(
            ghark.models.parse_wake_triggers("review, merged, "),
            frozenset({wt.REVIEW, wt.MERGED}),
        )
        self.assertEqual(
            ghark.models.parse_wake_triggers(["CI_FAILURE", "conflict"]),
            frozenset({wt.CI_FAILURE, wt.CONFLICT}),
        )
        self.assertEqual(
            ghark.models.parse_wake_triggers("+approved,-conflict"),
            (defaults | {wt.APPROVED}) - {wt.CONFLICT},
        )
        self.assertEqual(
            ghark.models.parse_wake_triggers(
                ["+ci_success", "+labeled", "-review"], base=custom_base
            ),
            frozenset({wt.CI_SUCCESS, wt.LABELED}),
        )

        for bad in (
            "bogus",
            "+bogus",
            "review,+approved",
            "+approved,review",
            "none,review",
            "+none",
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ghark.models.parse_wake_triggers(bad)

        with self.assertRaises(ValueError):
            ghark.models.parse_wake_triggers(["review", 123])  # type: ignore[list-item]

    def test_ghark_wake_on_reads_env_and_degrades_on_invalid(self) -> None:
        wt = ghark.models.WakeTrigger
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                ghark.config.ghark_wake_on(), ghark.models.DEFAULT_WAKE_TRIGGERS
            )
        with unittest.mock.patch.dict(
            os.environ, {"GHARK_WAKE_ON": "+approved,-conflict"}, clear=True
        ):
            self.assertEqual(
                ghark.config.ghark_wake_on(),
                (ghark.models.DEFAULT_WAKE_TRIGGERS | {wt.APPROVED}) - {wt.CONFLICT},
            )
        with (
            unittest.mock.patch.dict(
                os.environ, {"GHARK_WAKE_ON": "not_a_trigger"}, clear=True
            ),
            self.assertLogs("ghark", "WARNING"),
        ):
            self.assertEqual(
                ghark.config.ghark_wake_on(), ghark.models.DEFAULT_WAKE_TRIGGERS
            )

    def test_ci_failure_and_conflict_wake_once_per_head_oid_and_persist(self) -> None:
        wt = ghark.models.WakeTrigger
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        base_snap = dataclasses.replace(_snapshot(), head_oid="sha-a")
        state = ghark.session.SessionState(reviewers=frozenset({"reviewer"}))
        state.subscribe(ghark.models.WatchState.initial(pr, base_snap, "c0", cursor))

        def poll(
            seconds: int, snapshot: ghark.models.PullRequestSnapshot
        ) -> tuple[ghark.models.ActivityEvent, ...]:
            watch = state.watch(pr)
            assert watch is not None
            return state.record_poll(
                watch,
                ghark.models.PollResult(
                    snapshot=snapshot,
                    timeline_cursor=f"c{seconds}",
                    review_cursor=cursor + datetime.timedelta(seconds=seconds),
                    timeline_entries=(),
                    review_comments=(),
                ),
            )

        # First CI failure & conflict on sha-a wake once.
        broken_a = dataclasses.replace(
            base_snap,
            checks=ghark.models.CheckState.FAILURE,
            mergeable=ghark.models.Mergeability.CONFLICTING,
            merge_state=ghark.models.MergeState.DIRTY,
        )
        events = poll(30, broken_a)
        self.assertEqual(len(events), 2)
        self.assertEqual(
            state.pending_triggers(),
            {wt.CI_FAILURE: (pr,), wt.CONFLICT: (pr,)},
        )
        state.flush_pending()

        # Another failing state / merge_state flicker on sha-a does NOT re-wake.
        broken_a_error = dataclasses.replace(
            broken_a,
            checks=ghark.models.CheckState.ERROR,
            merge_state=ghark.models.MergeState.BLOCKED,
        )
        repeat_events = poll(60, broken_a_error)
        self.assertEqual(len(repeat_events), 2)
        self.assertEqual(state.pending_triggers(), {})
        state.flush_pending()

        # Persist across restart: sha-a remains deduplicated, sha-b wakes fresh.
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            ghark.store.save_session(
                state_dir, "s1", state.committed_watches(), state.reviewers
            )
            loaded = ghark.store.load_session(state_dir, "s1")
            assert loaded is not None
            restored = ghark.session.SessionState()
            restored.restore(loaded.watches, loaded.reviewers)
            watch_restored = restored.watch(pr)
            assert watch_restored is not None
            self.assertEqual(watch_restored.woken_ci_failure_oid, "sha-a")
            self.assertEqual(watch_restored.woken_conflict_oid, "sha-a")

            # Same sha-a after restart stays suppressed even if checks change back.
            restored.record_poll(
                watch_restored,
                ghark.models.PollResult(
                    snapshot=broken_a,
                    timeline_cursor="c90",
                    review_cursor=cursor + datetime.timedelta(seconds=90),
                    timeline_entries=(),
                    review_comments=(),
                ),
            )
            self.assertEqual(restored.pending_triggers(), {})
            restored.flush_pending()

            # New commit sha-b with UNKNOWN mergeability does not smear sha-a conflict.
            watch_b0 = restored.watch(pr)
            assert watch_b0 is not None
            unknown_b = dataclasses.replace(
                base_snap,
                head_oid="sha-b",
                checks=ghark.models.CheckState.UNKNOWN,
                mergeable=ghark.models.Mergeability.UNKNOWN,
                merge_state=ghark.models.MergeState.UNKNOWN,
            )
            restored.record_poll(
                watch_b0,
                ghark.models.PollResult(
                    snapshot=unknown_b,
                    timeline_cursor="c100",
                    review_cursor=cursor + datetime.timedelta(seconds=100),
                    timeline_entries=(ghark.models.CommitDetail("fix", "dev"),),
                    review_comments=(),
                ),
            )
            self.assertEqual(restored.pending_triggers(), {})
            restored.flush_pending()

            # When sha-b fails checks and still conflicts, both triggers wake once.
            watch_b1 = restored.watch(pr)
            assert watch_b1 is not None
            broken_b = dataclasses.replace(broken_a, head_oid="sha-b")
            restored.record_poll(
                watch_b1,
                ghark.models.PollResult(
                    snapshot=broken_b,
                    timeline_cursor="c120",
                    review_cursor=cursor + datetime.timedelta(seconds=120),
                    timeline_entries=(),
                    review_comments=(),
                ),
            )
            self.assertEqual(
                restored.pending_triggers(),
                {wt.CI_FAILURE: (pr,), wt.CONFLICT: (pr,)},
            )

            # Direct sha-b -> sha-c immediately conflicting wakes for sha-c.
            restored.flush_pending()
            watch_c = restored.watch(pr)
            assert watch_c is not None
            broken_c = dataclasses.replace(broken_b, head_oid="sha-c")
            restored.record_poll(
                watch_c,
                ghark.models.PollResult(
                    snapshot=broken_c,
                    timeline_cursor="c150",
                    review_cursor=cursor + datetime.timedelta(seconds=150),
                    timeline_entries=(ghark.models.CommitDetail("retry", "dev"),),
                    review_comments=(),
                ),
            )
            self.assertEqual(
                restored.pending_triggers(),
                {wt.CI_FAILURE: (pr,), wt.CONFLICT: (pr,)},
            )

    async def test_poller_raises_ci_failure_and_conflict_flag_once_per_head(
        self,
    ) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        base_snap = dataclasses.replace(_snapshot(), head_oid="sha-1")
        broken_snap = dataclasses.replace(
            base_snap,
            checks=ghark.models.CheckState.FAILURE,
            mergeable=ghark.models.Mergeability.CONFLICTING,
            merge_state=ghark.models.MergeState.DIRTY,
        )

        class BrokenGitHub(_SingleObservationGitHub):
            async def observation(
                self, watch: ghark.models.WatchState
            ) -> ghark.models.PollResult:
                return ghark.models.PollResult(broken_snap, "c1", cursor, (), ())

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            state = ghark.session.SessionState(reviewers=frozenset({"reviewer"}))
            state.subscribe(
                ghark.models.WatchState.initial(pr, base_snap, "c0", cursor)
            )
            poller = ghark.watcher.PullRequestPoller(
                github=BrokenGitHub(),  # type: ignore[arg-type]
                state=state,
                channel=ghark.channel.ClaudeChannel(),
                claude_session="s1",
                interval=30,
                batch_window=0,
                state_dir=state_dir,
            )

            await poller.poll()
            flag = ghark.wake.pending_flag("s1", state_dir=state_dir)
            self.assertEqual(
                json.loads(flag.read_text(encoding="utf-8"))["triggers"],
                {"ci_failure": ["owner/repo#12"], "conflict": ["owner/repo#12"]},
            )

            ghark.server.SessionService(
                state,
                BrokenGitHub(),  # type: ignore[arg-type]
                claude_session="s1",
                state_dir=state_dir,
            ).pending_events()
            self.assertFalse(flag.exists())

            # Polling the same broken head again raises no flag.
            await poller.poll()
            self.assertFalse(flag.exists())

    def test_opt_in_triggers_silent_by_default_and_wake_when_enabled(self) -> None:
        wt = ghark.models.WakeTrigger
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        start_snap = dataclasses.replace(
            _snapshot(),
            status=ghark.models.PullRequestStatus.CLOSED,
            checks=ghark.models.CheckState.PENDING,
            merge_state=ghark.models.MergeState.CLEAN,
        )
        next_snap = dataclasses.replace(
            start_snap,
            status=ghark.models.PullRequestStatus.OPEN,
            checks=ghark.models.CheckState.SUCCESS,
            merge_state=ghark.models.MergeState.BEHIND,
        )
        timeline = (
            ghark.models.ReviewDetail(
                actor="teammate", state=ghark.models.ReviewState.APPROVED
            ),
            ghark.models.ReviewDetail(
                actor="reviewer", state=ghark.models.ReviewState.APPROVED
            ),
            ghark.models.ReviewDetail(
                actor="reviewer",
                state=ghark.models.ReviewState.APPROVED,
                body=f"Self approval\n\n{ghark.models.CLAUDE_SIGNATURE}",
            ),
            ghark.models.LifecycleDetail(ghark.models.ActivityKind.REOPENED, "alice"),
            ghark.models.ReviewRequestedDetail(actor="alice", requested_reviewer="bob"),
            ghark.models.ReadyForReviewDetail(actor="alice"),
            ghark.models.LabeledDetail(label="ready", actor="alice"),
        )
        result = ghark.models.PollResult(
            snapshot=next_snap,
            timeline_cursor="c1",
            review_cursor=cursor + datetime.timedelta(seconds=30),
            timeline_entries=timeline,
            review_comments=(),
        )

        # Default wake_on: all opt-in triggers stay silent.
        default_state = ghark.session.SessionState(reviewers=frozenset({"reviewer"}))
        default_watch = ghark.models.WatchState.initial(pr, start_snap, "c0", cursor)
        default_state.subscribe(default_watch)
        default_state.record_poll(default_watch, result)
        self.assertEqual(default_state.pending_triggers(), {})

        # Opting into every workflow trigger wakes for all of them.
        opt_in = frozenset(
            {
                wt.APPROVED,
                wt.CI_SUCCESS,
                wt.BEHIND,
                wt.REOPENED,
                wt.REVIEW_REQUESTED,
                wt.READY_FOR_REVIEW,
                wt.LABELED,
            }
        )
        opted_state = ghark.session.SessionState(
            reviewers=frozenset({"reviewer"}), wake_on=opt_in
        )
        opted_watch = ghark.models.WatchState.initial(pr, start_snap, "c0", cursor)
        opted_state.subscribe(opted_watch)
        opted_state.record_poll(opted_watch, result)
        self.assertEqual(
            opted_state.pending_triggers(),
            dict.fromkeys(opt_in, (pr,)),
        )

        # Signed approval and non-reviewer approval never trigger APPROVED.
        for actor, body in (
            ("reviewer", f"Looks good\n\n{ghark.models.CLAUDE_SIGNATURE}"),
            ("teammate", "LGTM"),
        ):
            with self.subTest(actor=actor):
                ev = ghark.models.ActivityEvent.from_timeline(
                    pr,
                    next_snap,
                    ghark.models.ReviewDetail(
                        actor=actor,
                        state=ghark.models.ReviewState.APPROVED,
                        body=body,
                    ),
                ).for_reviewers(frozenset({"reviewer"}), frozenset({wt.APPROVED}))
                self.assertEqual(ev.wake_triggers, frozenset())

    def test_comment_edited_opt_in_deduplication_and_persistence(self) -> None:
        wt = ghark.models.WakeTrigger
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        t0 = datetime.datetime(2026, 1, 1, 12, 0, 0, tzinfo=datetime.UTC)
        t1 = t0 + datetime.timedelta(seconds=10)
        t2 = t0 + datetime.timedelta(seconds=20)
        t3 = t0 + datetime.timedelta(seconds=30)
        t_pre = t0 - datetime.timedelta(seconds=60)

        comment_new = ghark.models.ObservedReviewComment(
            ghark.models.ThreadCommentDetail(
                comment_id=10, body="Initial note", actor="reviewer"
            ),
            created_at=t1,
            updated_at=t1,
        )
        comment_edited_once = dataclasses.replace(
            comment_new,
            comment=dataclasses.replace(comment_new.comment, body="Edited note"),
            updated_at=t2,
        )
        comment_edited_twice = dataclasses.replace(
            comment_new,
            comment=dataclasses.replace(comment_new.comment, body="Edited again"),
            updated_at=t3,
        )
        pre_sub_edited_before = ghark.models.ObservedReviewComment(
            ghark.models.ThreadCommentDetail(
                comment_id=5, body="Old edit", actor="reviewer"
            ),
            created_at=t_pre,
            updated_at=t0 - datetime.timedelta(seconds=1),
        )
        pre_sub_edited_after = ghark.models.ObservedReviewComment(
            ghark.models.ThreadCommentDetail(
                comment_id=6, body="Pre-sub edited after sub", actor="reviewer"
            ),
            created_at=t_pre,
            updated_at=t2,
        )
        stranger_edit = ghark.models.ObservedReviewComment(
            ghark.models.ThreadCommentDetail(
                comment_id=7, body="Untrusted edit", actor="stranger"
            ),
            created_at=t_pre,
            updated_at=t2,
        )

        # Enabled via per-PR wake_on override.
        state = ghark.session.SessionState(reviewers=frozenset({"reviewer"}))
        watch0 = ghark.models.WatchState.initial(
            pr,
            _snapshot(),
            "c0",
            t0,
            wake_on=ghark.models.DEFAULT_WAKE_TRIGGERS | {wt.COMMENT_EDITED},
        )
        state.subscribe(watch0)

        # Poll 1: new comment arrives (THREAD_COMMENT, triggers REVIEW).
        events1 = state.record_poll(
            watch0,
            ghark.models.PollResult(
                _snapshot(), "c1", t1, (), (comment_new, pre_sub_edited_before)
            ),
        )
        self.assertEqual(
            [e.kind for e in events1], [ghark.models.ActivityKind.THREAD_COMMENT]
        )
        self.assertEqual(state.pending_triggers(), {wt.REVIEW: (pr,)})
        state.flush_pending()

        # Poll 2: comment 10 edited, pre-sub 6 edited after sub, stranger edits 7.
        watch1 = state.watch(pr)
        assert watch1 is not None
        events2 = state.record_poll(
            watch1,
            ghark.models.PollResult(
                _snapshot(),
                "c2",
                t2,
                (),
                (comment_edited_once, pre_sub_edited_after, stranger_edit),
            ),
        )
        self.assertEqual(
            [(e.kind, e.actor, e.actionable, e.wake_triggers) for e in events2],
            [
                (
                    ghark.models.ActivityKind.COMMENT_EDITED,
                    "reviewer",
                    True,
                    frozenset({wt.COMMENT_EDITED}),
                ),
                (
                    ghark.models.ActivityKind.COMMENT_EDITED,
                    "reviewer",
                    True,
                    frozenset({wt.COMMENT_EDITED}),
                ),
                (
                    ghark.models.ActivityKind.COMMENT_EDITED,
                    "stranger",
                    False,
                    frozenset(),
                ),
            ],
        )
        self.assertEqual(state.pending_triggers(), {wt.COMMENT_EDITED: (pr,)})
        state.flush_pending()

        # Poll 3 (overlap): same updated_at does not re-emit; persists across restart.
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            ghark.store.save_session(
                state_dir, "s1", state.committed_watches(), state.reviewers
            )
            loaded = ghark.store.load_session(state_dir, "s1")
            assert loaded is not None
            restarted = ghark.session.SessionState()
            restarted.restore(loaded.watches, loaded.reviewers)
            watch2 = restarted.watch(pr)
            assert watch2 is not None
            self.assertEqual(
                restarted.record_poll(
                    watch2,
                    ghark.models.PollResult(
                        _snapshot(), "c3", t2, (), (comment_edited_once,)
                    ),
                ),
                (),
            )
            # Poll 4: a newer edit timestamp DOES emit again.
            watch3 = restarted.watch(pr)
            assert watch3 is not None
            events4 = restarted.record_poll(
                watch3,
                ghark.models.PollResult(
                    _snapshot(), "c4", t3, (), (comment_edited_twice,)
                ),
            )
            self.assertEqual(
                [e.kind for e in events4], [ghark.models.ActivityKind.COMMENT_EDITED]
            )
            self.assertEqual(restarted.pending_triggers(), {wt.COMMENT_EDITED: (pr,)})

    def test_schema_parses_new_timeline_events_and_comment_updated_at(self) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        details = ghark.gh.gql_parse_timeline(
            [
                {
                    "__typename": "ReviewRequestedEvent",
                    "actor": {"login": "alice"},
                    "requestedReviewer": {"login": "bob"},
                },
                {
                    "__typename": "ReviewRequestedEvent",
                    "actor": {"login": "alice"},
                    "requestedReviewer": {"name": "platform-team"},
                },
                {
                    "__typename": "ReviewRequestedEvent",
                    "actor": {"login": "alice"},
                    "requestedReviewer": None,
                },
                {
                    "__typename": "ReadyForReviewEvent",
                    "actor": {"login": "alice"},
                },
                {
                    "__typename": "LabeledEvent",
                    "actor": {"login": "alice"},
                    "label": {"name": "needs-review"},
                },
            ],
            pr=pr,
        )
        self.assertEqual(
            details,
            (
                ghark.models.ReviewRequestedDetail(
                    actor="alice", requested_reviewer="bob"
                ),
                ghark.models.ReviewRequestedDetail(
                    actor="alice", requested_reviewer="platform-team"
                ),
                ghark.models.ReviewRequestedDetail(
                    actor="alice", requested_reviewer=""
                ),
                ghark.models.ReadyForReviewDetail(actor="alice"),
                ghark.models.LabeledDetail(label="needs-review", actor="alice"),
            ),
        )
        events = [ghark.models.ActivityEvent(pr, _snapshot(), d) for d in details]
        self.assertEqual(
            [e.summary for e in events],
            [
                "Review requested from bob",
                "Review requested from platform-team",
                "Review requested",
                "Pull request marked ready for review",
                "Labeled: needs-review",
            ],
        )
        self.assertEqual(events[0].as_dict()["requested_reviewer"], "bob")
        self.assertNotIn("requested_reviewer", events[2].as_dict())
        self.assertEqual(events[4].as_dict()["label"], "needs-review")

        comments = ghark.gh.rest_parse_review_comments(
            [
                {
                    "id": 1,
                    "created_at": "2026-01-01T00:00:00Z",
                    "updated_at": "2026-01-01T00:05:00Z",
                    "body": "edited",
                    "user": {"login": "alice"},
                },
                {
                    "id": 2,
                    "created_at": "2026-01-01T00:00:00Z",
                    "updated_at": "not-a-timestamp",
                    "body": "fallback",
                    "user": {"login": "alice"},
                },
                {
                    "id": 3,
                    "created_at": "2026-01-01T00:00:00Z",
                    "body": "omitted",
                    "user": {"login": "alice"},
                },
            ],
            pr=pr,
        )
        self.assertEqual(
            comments[0].updated_at,
            datetime.datetime(2026, 1, 1, 0, 5, 0, tzinfo=datetime.UTC),
        )
        self.assertIsNone(comments[1].updated_at)
        self.assertIsNone(comments[2].updated_at)

    async def test_subscribe_per_pr_overrides_persistence_and_tool_validation(
        self,
    ) -> None:
        wt = ghark.models.WakeTrigger
        pr1 = ghark.models.PullRequestRef("owner", "repo", 12)
        pr2 = ghark.models.PullRequestRef("owner", "repo", 13)
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)

        class StubGitHub:
            async def viewer_login(self) -> str:
                return "me"

            async def baseline(
                self, pr: ghark.models.PullRequestRef
            ) -> ghark.models.WatchState:
                return ghark.models.WatchState.initial(pr, _snapshot(), "c0", cursor)

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            state = ghark.session.SessionState(reviewers=frozenset({"owner-rev"}))
            service = ghark.server.SessionService(
                state,
                StubGitHub(),  # type: ignore[arg-type]
                claude_session="s1",
                state_dir=state_dir,
            )

            # Per-PR wake_on delta + reviewers override via MCP dispatch.
            res1 = await service.dispatch(
                "subscribe",
                {
                    "pr": "owner/repo#12",
                    "wake_on": "+approved,-conflict",
                    "reviewers": ["BotReviewer"],
                },
            )
            assert isinstance(res1, dict)
            self.assertEqual(res1["status"], "subscribed")
            self.assertEqual(res1["reviewers"], ["botreviewer"])
            self.assertIn("approved", res1["wake_on"])
            self.assertNotIn("conflict", res1["wake_on"])

            # Explicit empty overrides (wake_on="none", reviewers=[]).
            res2 = await service.dispatch(
                "subscribe",
                {"pr": "owner/repo#13", "wake_on": "none", "reviewers": []},
            )
            assert isinstance(res2, dict)
            self.assertEqual(res2["reviewers"], [])
            self.assertEqual(res2["wake_on"], [])

            # Invalid wake_on returns MCP error; unsubscribe rejects extra args.
            bad_sub = await service.dispatch(
                "subscribe", {"pr": "owner/repo#14", "wake_on": "nope"}
            )
            self.assertIsInstance(bad_sub, ghark.server.CallToolResult)
            assert isinstance(bad_sub, ghark.server.CallToolResult)
            self.assertTrue(bad_sub.isError)

            bad_unsub = await service.dispatch(
                "unsubscribe", {"pr": "owner/repo#12", "wake_on": "none"}
            )
            self.assertIsInstance(bad_unsub, ghark.server.CallToolResult)
            assert isinstance(bad_unsub, ghark.server.CallToolResult)
            self.assertTrue(bad_unsub.isError)

            # Per-PR reviewers override takes precedence over session default.
            watch1 = state.watch(pr1)
            assert watch1 is not None
            events = state.record_poll(
                watch1,
                ghark.models.PollResult(
                    _snapshot(),
                    "c1",
                    cursor + datetime.timedelta(seconds=10),
                    (
                        ghark.models.CommentDetail(actor="owner-rev", body="ignored"),
                        ghark.models.CommentDetail(actor="botreviewer", body="fix it"),
                    ),
                    (),
                ),
            )
            self.assertEqual([e.actionable for e in events], [False, True])
            self.assertEqual(state.pending_triggers(), {wt.REVIEW: (pr1,)})

            # Reload from disk and verify both watches preserved exact overrides.
            loaded = ghark.store.load_session(state_dir, "s1")
            assert loaded is not None
            by_pr = {w.pr: w for w in loaded.watches}
            self.assertEqual(
                by_pr[pr1].policy.wake_on,
                (ghark.models.DEFAULT_WAKE_TRIGGERS | {wt.APPROVED}) - {wt.CONFLICT},
            )
            self.assertEqual(by_pr[pr1].policy.reviewers, frozenset({"botreviewer"}))
            self.assertEqual(by_pr[pr2].policy.wake_on, frozenset())
            self.assertEqual(by_pr[pr2].policy.reviewers, frozenset())

            # Unknown saved wake trigger degrades with a warning instead of dropping.
            path = ghark.store.state_file(state_dir, "s1")
            raw = json.loads(path.read_text(encoding="utf-8"))
            raw["watches"][0]["wake_on"] = ["review", "future_trigger"]
            path.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertLogs("ghark", "WARNING"):
                degraded = ghark.store.load_session(state_dir, "s1")
            assert degraded is not None
            self.assertEqual(degraded.watches[0].policy.wake_on, frozenset({wt.REVIEW}))

    def test_server_instructions_document_ci_failure_and_conflict_guardrails(
        self,
    ) -> None:
        instructions = ghark.server.SERVER_INSTRUCTIONS.lower()
        self.assertIn("failing ci checks", instructions)
        self.assertIn("merge conflicts", instructions)
        self.assertIn("flaky", instructions)
        self.assertIn("stop and report", instructions)

    def test_split_brain_unknown_mergeability_and_empty_head_reconciliation(
        self,
    ) -> None:
        wt = ghark.models.WakeTrigger
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)

        # (CONFLICTING, DRAFT) on sha-a -> new sha-b with (UNKNOWN, UNKNOWN)
        # or (UNKNOWN, DRAFT) must not smear or emit spurious merge events.
        draft_conflict = dataclasses.replace(
            _snapshot(),
            head_oid="sha-a",
            mergeable=ghark.models.Mergeability.CONFLICTING,
            merge_state=ghark.models.MergeState.DRAFT,
        )
        new_both_unknown = dataclasses.replace(
            draft_conflict,
            head_oid="sha-b",
            mergeable=ghark.models.Mergeability.UNKNOWN,
            merge_state=ghark.models.MergeState.UNKNOWN,
        )
        reconciled_unknown = new_both_unknown.reconcile_with(draft_conflict)
        self.assertEqual(
            reconciled_unknown.mergeable, ghark.models.Mergeability.UNKNOWN
        )
        self.assertEqual(
            reconciled_unknown.merge_state, ghark.models.MergeState.UNKNOWN
        )
        self.assertEqual(
            reconciled_unknown.changes_from(
                draft_conflict, (ghark.models.CommitDetail("fix", "dev"),)
            ),
            (),
        )

        new_half_unknown = dataclasses.replace(
            draft_conflict,
            head_oid="sha-b",
            mergeable=ghark.models.Mergeability.UNKNOWN,
            merge_state=ghark.models.MergeState.DRAFT,
        )
        reconciled_half = new_half_unknown.reconcile_with(draft_conflict)
        self.assertEqual(reconciled_half.mergeable, ghark.models.Mergeability.UNKNOWN)
        self.assertEqual(reconciled_half.merge_state, ghark.models.MergeState.DRAFT)
        self.assertEqual(
            reconciled_half.changes_from(
                draft_conflict, (ghark.models.CommitDetail("fix", "dev"),)
            ),
            (),
        )

        # (CONFLICTING, BEHIND) -> new sha-b (UNKNOWN, UNKNOWN) never wakes BEHIND.
        behind_conflict = dataclasses.replace(
            draft_conflict, merge_state=ghark.models.MergeState.BEHIND
        )
        state = ghark.session.SessionState(wake_on=frozenset({wt.CONFLICT, wt.BEHIND}))
        watch = ghark.models.WatchState.initial(pr, behind_conflict, "c0", cursor)
        state.subscribe(watch)
        events = state.record_poll(
            watch,
            ghark.models.PollResult(
                new_both_unknown,
                "c1",
                cursor + datetime.timedelta(seconds=10),
                (ghark.models.CommitDetail("rebase", "dev"),),
                (),
            ),
        )
        self.assertEqual([e.kind for e in events], [ghark.models.ActivityKind.COMMIT])
        self.assertEqual(state.pending_triggers(), {})

        # Transiently empty head_oid is treated as same_head in reconcile_with.
        empty_head = dataclasses.replace(
            draft_conflict,
            head_oid="",
            checks=ghark.models.CheckState.UNKNOWN,
            mergeable=ghark.models.Mergeability.UNKNOWN,
            merge_state=ghark.models.MergeState.UNKNOWN,
        )
        reconciled_empty = empty_head.reconcile_with(draft_conflict)
        self.assertEqual(reconciled_empty.checks, draft_conflict.checks)
        self.assertEqual(reconciled_empty.mergeable, draft_conflict.mergeable)
        self.assertEqual(reconciled_empty.merge_state, draft_conflict.merge_state)

    def test_ci_failure_pending_flicker_suppressed_and_empty_head_oid_behavior(
        self,
    ) -> None:
        wt = ghark.models.WakeTrigger
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        passing = dataclasses.replace(_snapshot(), head_oid="sha-a")
        failing = dataclasses.replace(passing, checks=ghark.models.CheckState.FAILURE)
        pending = dataclasses.replace(passing, checks=ghark.models.CheckState.PENDING)

        state = ghark.session.SessionState()
        state.subscribe(ghark.models.WatchState.initial(pr, passing, "c0", cursor))

        def poll(seconds: int, snap: ghark.models.PullRequestSnapshot) -> None:
            watch = state.watch(pr)
            assert watch is not None
            state.record_poll(
                watch,
                ghark.models.PollResult(
                    snap,
                    f"c{seconds}",
                    cursor + datetime.timedelta(seconds=seconds),
                    (),
                    (),
                ),
            )

        poll(10, failing)
        self.assertEqual(state.pending_triggers(), {wt.CI_FAILURE: (pr,)})
        state.flush_pending()

        # FAILURE -> PENDING -> FAILURE on the same sha-a stays suppressed.
        poll(20, pending)
        self.assertEqual(state.pending_triggers(), {})
        state.flush_pending()
        poll(30, failing)
        self.assertEqual(state.pending_triggers(), {})

        # Empty head_oid does not falsely match initial woken_ci_failure_oid == "".
        empty_start = dataclasses.replace(passing, head_oid="")
        empty_fail = dataclasses.replace(
            empty_start, checks=ghark.models.CheckState.FAILURE
        )
        empty_watch = ghark.models.WatchState.initial(pr, empty_start, "c0", cursor)
        next_empty, empty_events = empty_watch.apply_poll(
            ghark.models.PollResult(empty_fail, "c1", cursor, (), ()),
            frozenset(),
        )
        self.assertEqual(empty_events[0].wake_triggers, frozenset({wt.CI_FAILURE}))
        self.assertEqual(next_empty.woken_ci_failure_oid, "")

    def test_comment_edited_edge_cases_latest_per_id_offsets_and_pending_review(
        self,
    ) -> None:
        wt = ghark.models.WakeTrigger
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        t0 = datetime.datetime(2026, 1, 1, 12, 0, 0, tzinfo=datetime.UTC)
        t1 = t0 + datetime.timedelta(seconds=10)
        t2 = t0 + datetime.timedelta(seconds=20)
        t3 = t0 + datetime.timedelta(seconds=30)
        t_pre = t0 - datetime.timedelta(seconds=60)
        plus2 = datetime.timezone(datetime.timedelta(hours=2))

        with self.assertRaises(ValueError):
            ghark.models.ObservedReviewComment(
                ghark.models.ThreadCommentDetail(comment_id=1, body="naive"),
                created_at=t0,
                updated_at=datetime.datetime(2026, 1, 1, 12, 0, 0),
            )

        state = ghark.session.SessionState(
            reviewers=frozenset({"reviewer"}),
            wake_on=ghark.models.DEFAULT_WAKE_TRIGGERS | {wt.COMMENT_EDITED},
        )
        watch0 = ghark.models.WatchState.initial(
            pr, _snapshot(), "c0", t0, pending_review_ids=frozenset({500})
        )
        state.subscribe(watch0)

        # Pre-sub edit (before t0) is ignored AND not stored in seen_comment_edits.
        pre_sub_old = ghark.models.ObservedReviewComment(
            ghark.models.ThreadCommentDetail(
                comment_id=1, body="old edit", actor="reviewer"
            ),
            created_at=t_pre,
            updated_at=t0 - datetime.timedelta(seconds=1),
        )
        # Pending review comment submitted at t1: emitted once as THREAD_COMMENT,
        # not re-emitted on overlap.
        pending_comment = ghark.models.ObservedReviewComment(
            ghark.models.ThreadCommentDetail(
                comment_id=2, body="pending draft", actor="reviewer", review_id=500
            ),
            created_at=t_pre,
            updated_at=t1,
        )
        # Unedited comment (updated_at == created_at).
        unedited = ghark.models.ObservedReviewComment(
            ghark.models.ThreadCommentDetail(
                comment_id=3, body="plain", actor="reviewer"
            ),
            created_at=t1,
            updated_at=t1,
        )
        events1 = state.record_poll(
            watch0,
            ghark.models.PollResult(
                _snapshot(), "c1", t1, (), (pre_sub_old, pending_comment, unedited)
            ),
        )
        self.assertEqual(
            [(e.kind, e.detail.comment_id) for e in events1],  # type: ignore[union-attr]
            [
                (ghark.models.ActivityKind.THREAD_COMMENT, 2),
                (ghark.models.ActivityKind.THREAD_COMMENT, 3),
            ],
        )
        watch1 = state.watch(pr)
        assert watch1 is not None
        self.assertEqual(watch1.cursors.seen_comment_edits, frozenset({(2, t1)}))
        state.flush_pending()

        # Overlap poll with pending comment, unedited comment, and signed reviewer edit.
        signed_edit = ghark.models.ObservedReviewComment(
            ghark.models.ThreadCommentDetail(
                comment_id=4,
                body=f"Agent edit\n\n{ghark.models.CLAUDE_SIGNATURE}",
                actor="reviewer",
            ),
            created_at=t_pre,
            updated_at=t2,
        )
        edit_offset = dataclasses.replace(
            unedited,
            comment=dataclasses.replace(unedited.comment, body="edit 1"),
            updated_at=t2.astimezone(plus2),
        )
        events2 = state.record_poll(
            watch1,
            ghark.models.PollResult(
                _snapshot(),
                "c2",
                t2,
                (),
                (pending_comment, unedited, signed_edit, edit_offset),
            ),
        )
        self.assertEqual(
            [(e.kind, e.actionable, e.wake_triggers) for e in events2],
            [
                (ghark.models.ActivityKind.COMMENT_EDITED, False, frozenset()),
                (
                    ghark.models.ActivityKind.COMMENT_EDITED,
                    True,
                    frozenset({wt.COMMENT_EDITED}),
                ),
            ],
        )
        state.flush_pending()

        # Same edit in UTC matches the +02:00 normalized timestamp (no duplicate).
        watch2 = state.watch(pr)
        assert watch2 is not None
        edit_utc = dataclasses.replace(
            unedited,
            comment=dataclasses.replace(unedited.comment, body="edit 1"),
            updated_at=t2,
        )
        self.assertEqual(
            state.record_poll(
                watch2,
                ghark.models.PollResult(_snapshot(), "c3", t2, (), (edit_utc,)),
            ),
            (),
        )

        # Second edit to comment 3 replaces prior timestamp (bounded 1 entry per ID).
        watch3 = state.watch(pr)
        assert watch3 is not None
        edit_newer = dataclasses.replace(
            unedited,
            comment=dataclasses.replace(unedited.comment, body="edit 2"),
            updated_at=t3,
        )
        events4 = state.record_poll(
            watch3,
            ghark.models.PollResult(_snapshot(), "c4", t3, (), (edit_newer,)),
        )
        self.assertEqual(len(events4), 1)
        watch4 = state.watch(pr)
        assert watch4 is not None
        entries_for_3 = [
            ts for cid, ts in watch4.cursors.seen_comment_edits if cid == 3
        ]
        self.assertEqual(entries_for_3, [t3])

    def test_layer0_primitives_and_watch_cursors_invariants(self) -> None:
        plus2 = datetime.timezone(datetime.timedelta(hours=2))
        t_plus2 = datetime.datetime(2026, 1, 1, 14, 0, 10, 500_000, tzinfo=plus2)
        self.assertEqual(
            ghark.models.format_utc_iso(t_plus2), "2026-01-01T12:00:10.500000Z"
        )
        self.assertEqual(
            ghark.models.format_utc_iso(t_plus2, timespec="seconds"),
            "2026-01-01T12:00:10Z",
        )
        with self.assertRaises(ValueError):
            ghark.models.format_utc_iso(datetime.datetime(2026, 1, 1, 12, 0))

        self.assertEqual(
            ghark.models.resolve_github_host({}), ghark.models.DEFAULT_GITHUB_HOST
        )
        self.assertEqual(
            ghark.models.resolve_github_host(
                {"GHARK_HOST": "ghe.example.com", "GH_HOST": "other.example.com"}
            ),
            "ghe.example.com",
        )
        self.assertEqual(
            ghark.models.resolve_github_host(
                {"GHARK_HOST": "  ", "GH_HOST": "ghe.example.com"}
            ),
            "ghe.example.com",
        )
        with self.assertRaises(ValueError):
            ghark.models.resolve_github_host({"GHARK_HOST": "https://bad.example.com"})

        with self.assertRaises(ValueError):
            ghark.models.parse_wake_triggers("", allow_empty=False)
        with self.assertRaises(ValueError):
            ghark.models.parse_wake_triggers(["", "  "], allow_empty=False)

        t0 = datetime.datetime(2026, 1, 1, 12, 0, tzinfo=datetime.UTC)
        t1 = datetime.datetime(2026, 1, 1, 12, 1, tzinfo=datetime.UTC)
        t2_offset = datetime.datetime(2026, 1, 1, 14, 2, tzinfo=plus2)
        t2_utc = datetime.datetime(2026, 1, 1, 12, 2, tzinfo=datetime.UTC)
        cursors = ghark.models.WatchCursors(
            timeline="c1",
            review=t0,
            subscribed_at=t0,
            seen_comment_edits=frozenset({(5, t1), (5, t2_offset)}),
        )
        self.assertEqual(cursors.seen_comment_edits, frozenset({(5, t2_utc)}))
        (only_id, only_ts) = next(iter(cursors.seen_comment_edits))
        self.assertEqual(only_id, 5)
        self.assertIs(only_ts.tzinfo, datetime.UTC)

        for bad_edit in (
            (5, datetime.datetime(2026, 1, 1, 12, 0)),
            (0, t0),
            (-1, t0),
            (True, t0),
            (False, t0),
        ):
            with self.subTest(bad_edit=bad_edit), self.assertRaises(ValueError):
                ghark.models.WatchCursors(
                    timeline="c1",
                    review=t0,
                    subscribed_at=t0,
                    seen_comment_edits=frozenset({bad_edit}),
                )

        hints = get_type_hints(ghark.models.ActivityEvent)
        self.assertIs(hints["pr"], ghark.models.PullRequestRef)
        self.assertIs(hints["snapshot"], ghark.models.PullRequestSnapshot)

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            pr = ghark.models.PullRequestRef("owner", "repo", 12)
            watch = ghark.models.WatchState(
                pr=pr, snapshot=_snapshot(), cursors=cursors
            )
            ghark.store.save_session(state_dir, "s-edits", (watch,), frozenset())
            raw = json.loads(
                ghark.store.state_file(state_dir, "s-edits").read_text(encoding="utf-8")
            )
            self.assertEqual(
                raw["watches"][0]["seen_comment_edits"],
                [[5, "2026-01-01T12:02:00Z"]],
            )
            loaded = ghark.store.load_session(state_dir, "s-edits")
            assert loaded is not None
            self.assertEqual(loaded.watches, (watch,))

        self.assertFalse(hasattr(ghark.models, "ChannelMessage"))

    def test_schema_edge_cases_for_empty_labels_bots_and_comment_updated_at(
        self,
    ) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        details = ghark.gh.gql_parse_timeline(
            [
                {
                    "__typename": "ReviewRequestedEvent",
                    "actor": {"login": "alice"},
                    "requestedReviewer": {"login": "dependabot"},
                },
                {
                    "__typename": "ReviewRequestedEvent",
                    "actor": {"login": "alice"},
                    "requestedReviewer": {"login": "imported-user"},
                },
                {
                    "__typename": "ReviewRequestedEvent",
                    "actor": {"login": "alice"},
                    "requestedReviewer": {},
                },
                {
                    "__typename": "LabeledEvent",
                    "actor": {"login": "alice"},
                    "label": None,
                },
                {
                    "__typename": "LabeledEvent",
                    "actor": {"login": "alice"},
                    "label": {"name": None},
                },
            ],
            pr=pr,
        )
        self.assertEqual(
            details,
            (
                ghark.models.ReviewRequestedDetail(
                    actor="alice", requested_reviewer="dependabot"
                ),
                ghark.models.ReviewRequestedDetail(
                    actor="alice", requested_reviewer="imported-user"
                ),
                ghark.models.ReviewRequestedDetail(
                    actor="alice", requested_reviewer=""
                ),
                ghark.models.LabeledDetail(label="", actor="alice"),
                ghark.models.LabeledDetail(label="", actor="alice"),
            ),
        )
        empty_label_event = ghark.models.ActivityEvent(pr, _snapshot(), details[3])
        self.assertEqual(empty_label_event.summary, "Pull request labeled")
        self.assertNotIn("label", empty_label_event.as_dict())

        comments = ghark.gh.rest_parse_review_comments(
            [
                {
                    "id": 1,
                    "created_at": "2026-01-01T00:00:00Z",
                    "updated_at": None,
                    "body": "null updated",
                    "user": {"login": "alice"},
                },
                {
                    "id": 2,
                    "created_at": "2026-01-01T00:00:00Z",
                    "updated_at": "",
                    "body": "empty updated",
                    "user": {"login": "alice"},
                },
                {
                    "id": 3,
                    "created_at": "2026-01-01T00:00:00Z",
                    "updated_at": "2026-01-01T00:05:00",
                    "body": "naive updated",
                    "user": {"login": "alice"},
                },
            ],
            pr=pr,
        )
        self.assertEqual([c.updated_at for c in comments], [None, None, None])

    def test_store_loads_legacy_v1_and_rejects_malformed_seen_comment_edits(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            path = ghark.store.state_file(state_dir, "s1")
            legacy_watch = {
                "pr": {"owner": "owner", "repo": "repo", "number": 12},
                "snapshot": {
                    "status": "OPEN",
                    "mergeable": "MERGEABLE",
                    "merge_state": "CLEAN",
                    "head_oid": "abc123",
                    "checks": "SUCCESS",
                    "title": "Legacy PR",
                    "url": "https://github.com/owner/repo/pull/12",
                },
                "timeline_cursor": "c1",
                "review_cursor": "2026-01-01T00:00:00Z",
                "subscribed_at": "2026-01-01T00:00:00Z",
                "seen_comment_ids": [1, 2],
                "pending_review_ids": [],
                "updated_at": "2026-01-01T00:00:00Z",
            }
            path.write_text(
                json.dumps(
                    {"version": 1, "reviewers": ["alice"], "watches": [legacy_watch]}
                ),
                encoding="utf-8",
            )
            loaded = ghark.store.load_session(state_dir, "s1")
            assert loaded is not None
            self.assertEqual(len(loaded.watches), 1)
            w = loaded.watches[0]
            self.assertIsNone(w.policy.wake_on)
            self.assertIsNone(w.policy.reviewers)
            self.assertEqual(w.woken_ci_failure_oid, "")
            self.assertEqual(w.woken_conflict_oid, "")
            self.assertEqual(w.cursors.seen_comment_edits, frozenset())

            for bad_edits in (
                [[True, "2026-01-01T00:00:00Z"]],
                [[0, "2026-01-01T00:00:00Z"]],
                [[1, ""]],
                [[1, "not-a-date"]],
                [[1, "2026-01-01T00:00:00"]],
                [[1]],
            ):
                with self.subTest(bad_edits=bad_edits):
                    malformed = dict(legacy_watch, seen_comment_edits=bad_edits)
                    path.write_text(
                        json.dumps(
                            {
                                "version": 1,
                                "reviewers": ["alice"],
                                "watches": [malformed],
                            }
                        ),
                        encoding="utf-8",
                    )
                    with self.assertLogs("ghark", "WARNING"):
                        self.assertIsNone(ghark.store.load_session(state_dir, "s1"))

    async def test_subscribe_validation_idempotency_and_reviewer_overrides(
        self,
    ) -> None:
        wt = ghark.models.WakeTrigger
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)

        class StubGitHub:
            async def viewer_login(self) -> str:
                return "me"

            async def baseline(
                self, target: ghark.models.PullRequestRef
            ) -> ghark.models.WatchState:
                return ghark.models.WatchState.initial(
                    target, _snapshot(), "c0", cursor
                )

        state = ghark.session.SessionState(reviewers=frozenset({"session-rev"}))
        service = ghark.server.SessionService(
            state,
            StubGitHub(),  # type: ignore[arg-type]
        )

        # Reject empty/blank wake_on and non-string reviewers.
        for bad_args in (
            {"pr": "owner/repo#12", "wake_on": ""},
            {"pr": "owner/repo#12", "wake_on": " , "},
            {"pr": "owner/repo#12", "wake_on": []},
            {"pr": "owner/repo#12", "reviewers": [123]},
        ):
            with self.subTest(bad_args=bad_args):
                res = await service.dispatch("subscribe", bad_args)
                self.assertIsInstance(res, ghark.server.CallToolResult)
                assert isinstance(res, ghark.server.CallToolResult)
                self.assertTrue(res.isError)

        # Inherit default reviewers when reviewers is omitted (None).
        first = await service.dispatch(
            "subscribe", {"pr": "owner/repo#12", "wake_on": "+approved"}
        )
        assert isinstance(first, dict)
        self.assertEqual(first["reviewers"], ["session-rev"])
        watch_before = state.watch(pr)
        assert watch_before is not None
        self.assertIsNone(watch_before.policy.reviewers)
        self.assertEqual(
            watch_before.policy.wake_on,
            ghark.models.DEFAULT_WAKE_TRIGGERS | {wt.APPROVED},
        )

        # Re-subscribing with different casing and no overrides is idempotent.
        again = await service.dispatch("subscribe", {"pr": "OWNER/REPO#12"})
        assert isinstance(again, dict)
        self.assertEqual(again["status"], "already_subscribed")
        self.assertIs(state.watch(pr), watch_before)

        # Re-subscribing with wake_on/reviewers updates the watch in place.
        updated = await service.dispatch(
            "subscribe",
            {
                "pr": "OWNER/REPO#12",
                "wake_on": "+labeled",
                "reviewers": ["someone-else"],
            },
        )
        assert isinstance(updated, dict)
        self.assertEqual(updated["status"], "updated")
        self.assertEqual(updated["reviewers"], ["someone-else"])
        self.assertIn("approved", updated["wake_on"])
        self.assertIn("labeled", updated["wake_on"])
        watch_after = state.watch(pr)
        assert watch_after is not None
        self.assertEqual(watch_after.cursors, watch_before.cursors)
        self.assertEqual(watch_after.policy.reviewers, frozenset({"someone-else"}))
        self.assertEqual(
            watch_after.policy.wake_on,
            ghark.models.DEFAULT_WAKE_TRIGGERS | {wt.APPROVED, wt.LABELED},
        )

        # Explicit empty reviewers=[] overrides session default to no reviewers.
        empty_rev = await service.dispatch(
            "subscribe", {"pr": "owner/repo#13", "reviewers": []}
        )
        assert isinstance(empty_rev, dict)
        self.assertEqual(empty_rev["reviewers"], [])
        watch13 = state.watch(ghark.models.PullRequestRef("owner", "repo", 13))
        assert watch13 is not None
        self.assertEqual(watch13.policy.reviewers, frozenset())

    def test_reopened_trigger_keeps_closed_watch_alive_until_reopened(self) -> None:
        wt = ghark.models.WakeTrigger
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        t0 = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        open_snap = _snapshot()
        closed_snap = dataclasses.replace(
            open_snap, status=ghark.models.PullRequestStatus.CLOSED
        )
        merged_snap = dataclasses.replace(
            open_snap, status=ghark.models.PullRequestStatus.MERGED
        )

        # Without REOPENED enabled, closing drops the watch immediately.
        default_state = ghark.session.SessionState(reviewers=frozenset({"reviewer"}))
        default_watch = ghark.models.WatchState.initial(pr, open_snap, "c0", t0)
        default_state.subscribe(default_watch)
        default_state.record_poll(
            default_watch,
            ghark.models.PollResult(
                closed_snap, "c1", t0 + datetime.timedelta(seconds=10), (), ()
            ),
        )
        self.assertIsNone(default_state.watch(pr))

        # With REOPENED enabled (session or per-PR), a CLOSED PR stays watched
        # and wakes when subsequently reopened.
        reopen_state = ghark.session.SessionState(
            reviewers=frozenset({"reviewer"}),
            wake_on=ghark.models.DEFAULT_WAKE_TRIGGERS | {wt.REOPENED},
        )
        watch = ghark.models.WatchState.initial(pr, open_snap, "c0", t0)
        reopen_state.subscribe(watch)

        close_events = reopen_state.record_poll(
            watch,
            ghark.models.PollResult(
                closed_snap, "c1", t0 + datetime.timedelta(seconds=10), (), ()
            ),
        )
        self.assertEqual(
            [e.kind for e in close_events], [ghark.models.ActivityKind.CLOSED]
        )
        closed_watch = reopen_state.watch(pr)
        assert closed_watch is not None
        self.assertEqual(
            closed_watch.snapshot.status, ghark.models.PullRequestStatus.CLOSED
        )

        # Staying closed emits no duplicate events.
        self.assertEqual(
            reopen_state.record_poll(
                closed_watch,
                ghark.models.PollResult(
                    closed_snap, "c1", t0 + datetime.timedelta(seconds=20), (), ()
                ),
            ),
            (),
        )
        closed_watch2 = reopen_state.watch(pr)
        assert closed_watch2 is not None

        # Reopening emits REOPENED and triggers WakeTrigger.REOPENED.
        reopen_events = reopen_state.record_poll(
            closed_watch2,
            ghark.models.PollResult(
                open_snap, "c2", t0 + datetime.timedelta(seconds=30), (), ()
            ),
        )
        self.assertEqual(
            [e.kind for e in reopen_events], [ghark.models.ActivityKind.REOPENED]
        )
        self.assertEqual(reopen_events[0].wake_triggers, frozenset({wt.REOPENED}))

        # Merging still drops the watch unconditionally (cannot be reopened).
        reopened_watch = reopen_state.watch(pr)
        assert reopened_watch is not None
        reopen_state.record_poll(
            reopened_watch,
            ghark.models.PollResult(
                merged_snap, "c3", t0 + datetime.timedelta(seconds=40), (), ()
            ),
        )
        self.assertIsNone(reopen_state.watch(pr))

    def test_ci_and_conflict_suppression_resets_after_recovery_on_same_head(
        self,
    ) -> None:
        wt = ghark.models.WakeTrigger
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        t0 = datetime.datetime(2026, 1, 1, 12, 0, 0, tzinfo=datetime.UTC)
        clean = dataclasses.replace(_snapshot(), head_oid="sha-a")
        failing = dataclasses.replace(clean, checks=ghark.models.CheckState.FAILURE)
        conflicting = dataclasses.replace(
            clean,
            mergeable=ghark.models.Mergeability.CONFLICTING,
            merge_state=ghark.models.MergeState.DIRTY,
        )

        state = ghark.session.SessionState()
        state.subscribe(ghark.models.WatchState.initial(pr, clean, "c0", t0))

        def poll(sec: int, snap: ghark.models.PullRequestSnapshot) -> None:
            w = state.watch(pr)
            assert w is not None
            state.record_poll(
                w,
                ghark.models.PollResult(
                    snap, f"c{sec}", t0 + datetime.timedelta(seconds=sec), (), ()
                ),
            )

        # CI fails -> recovers to SUCCESS -> fails again on same sha-a: re-wakes.
        poll(10, failing)
        self.assertEqual(state.pending_triggers(), {wt.CI_FAILURE: (pr,)})
        state.flush_pending()
        poll(20, clean)
        self.assertEqual(state.pending_triggers(), {})
        state.flush_pending()
        poll(30, failing)
        self.assertEqual(state.pending_triggers(), {wt.CI_FAILURE: (pr,)})
        state.flush_pending()

        # Conflict -> recovers to MERGEABLE/CLEAN -> conflicts again: re-wakes.
        poll(40, conflicting)
        self.assertEqual(state.pending_triggers(), {wt.CONFLICT: (pr,)})
        state.flush_pending()
        poll(50, clean)
        self.assertEqual(state.pending_triggers(), {})
        state.flush_pending()
        poll(60, conflicting)
        self.assertEqual(state.pending_triggers(), {wt.CONFLICT: (pr,)})
