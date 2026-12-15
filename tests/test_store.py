"""Tests for atomic per-session checkpoint persistence."""

import dataclasses
import datetime
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from typing import Any

from _helpers import (
    _QuietGitHub,
    _snapshot,
)

import ghark.config
import ghark.gh
import ghark.gh.client
import ghark.gh.gql
import ghark.gh.schema
import ghark.git
import ghark.models
import ghark.server
import ghark.session
import ghark.store
import ghark.wake


class SessionStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state_dir = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_round_trip_preserves_all_watch_fields_and_leaves_no_staging_file(
        self,
    ) -> None:
        subscribed_at = datetime.datetime(2026, 1, 1, 12, 0, tzinfo=datetime.UTC)
        review_cursor = datetime.datetime(2026, 1, 1, 12, 5, tzinfo=datetime.UTC)
        pr_b = ghark.models.PullRequestRef("Owner", "Repo", 20)
        pr_a = ghark.models.PullRequestRef("alpha", "beta", 3)
        watch_b = ghark.models.WatchState(
            pr=pr_b,
            snapshot=ghark.models.PullRequestSnapshot(
                status=ghark.models.PullRequestStatus.OPEN,
                mergeable=ghark.models.Mergeability.CONFLICTING,
                merge_state=ghark.models.MergeState.DIRTY,
                head_oid="deadbeef",
                checks=ghark.models.CheckState.FAILURE,
                title="Fix edge case",
                url="https://github.com/Owner/Repo/pull/20",
            ),
            cursors=ghark.models.WatchCursors(
                timeline="cursor-20",
                review=review_cursor,
                subscribed_at=subscribed_at,
                seen_comment_ids=frozenset({30, 10, 20}),
                pending_review_ids=frozenset({7, 2}),
                updated_at="2026-01-01T12:04:00Z",
            ),
        )
        watch_a = ghark.models.WatchState(
            pr=pr_a,
            snapshot=_snapshot(),
            cursors=ghark.models.WatchCursors(
                timeline=None,
                review=subscribed_at,
                subscribed_at=subscribed_at,
            ),
        )

        ghark.store.save_session(
            self.state_dir,
            "session-1",
            [watch_b, watch_a],
            frozenset({"Bob", "alice"}),
        )

        files = [path.name for path in self.state_dir.iterdir()]
        self.assertEqual(files, ["session-1.state.json"])

        raw = json.loads(
            ghark.store.state_file(self.state_dir, "session-1").read_text()
        )
        self.assertEqual(raw["version"], ghark.store.STATE_VERSION)
        self.assertEqual(raw["reviewers"], ["alice", "bob"])
        self.assertEqual(
            [entry["pr"]["number"] for entry in raw["watches"]],
            [3, 20],
        )
        self.assertEqual(raw["watches"][1]["seen_comment_ids"], [10, 20, 30])
        self.assertEqual(raw["watches"][1]["pending_review_ids"], [2, 7])

        loaded = ghark.store.load_session(self.state_dir, "session-1")
        assert loaded is not None
        self.assertEqual(loaded.reviewers, frozenset({"alice", "bob"}))
        self.assertEqual(loaded.watches, (watch_a, watch_b))

    def test_load_missing_file_returns_none_silently(self) -> None:
        with self.assertNoLogs("ghark", "WARNING"):
            self.assertIsNone(ghark.store.load_session(self.state_dir, "missing"))

    def test_load_corrupt_wrong_version_and_non_dict_warn_and_return_none(self) -> None:
        path = ghark.store.state_file(self.state_dir, "s1")
        cases = [
            ("{not json", "json"),
            ("[]", "object"),
            (json.dumps({"version": 2, "watches": [], "reviewers": []}), "version"),
            (json.dumps({"version": True, "watches": [], "reviewers": []}), "version"),
            (json.dumps({"version": "1", "watches": [], "reviewers": []}), "version"),
            (json.dumps({"version": 1.0, "watches": [], "reviewers": []}), "version"),
            (json.dumps({"watches": []}), "version"),
            (json.dumps({"version": 1, "watches": "bad"}), "watches"),
            (json.dumps({"version": 1, "watches": None}), "watches"),
        ]
        for content, expected_word in cases:
            with self.subTest(content=content):
                path.write_text(content, encoding="utf-8")
                with self.assertLogs("ghark", "WARNING") as logs:
                    self.assertIsNone(ghark.store.load_session(self.state_dir, "s1"))
                self.assertIn("s1", logs.output[0])
                self.assertIn(expected_word, logs.output[0].lower())
                self.assertNotIn("\n", logs.output[0])

        # Invalid UTF-8 bytes also degrade gracefully with a warning.
        path.write_bytes(b"\xff\xfe\xfd")
        with self.assertLogs("ghark", "WARNING") as logs:
            self.assertIsNone(ghark.store.load_session(self.state_dir, "s1"))
        self.assertIn("s1", logs.output[0])

    def test_load_tolerates_extra_keys_unknown_enums_and_skips_bad_watches(
        self,
    ) -> None:
        path = ghark.store.state_file(self.state_dir, "s-mixed")
        good_watch = {
            "pr": {"owner": "owner", "repo": "repo", "number": 12, "extra_pr": True},
            "snapshot": {
                "status": "FUTURE_STATUS",
                "mergeable": "FUTURE_MERGEABLE",
                "merge_state": "FUTURE_STATE",
                "head_oid": "abc123",
                "checks": "FUTURE_CHECK",
                "title": "Example",
                "url": "https://github.com/owner/repo/pull/12",
                "extra_snap": 1,
            },
            "timeline_cursor": "c1",
            "review_cursor": "2026-01-01T00:05:00+00:00",
            "subscribed_at": "2026-01-01T00:00:00+00:00",
            "seen_comment_ids": [5],
            "pending_review_ids": [9],
            "updated_at": "2026-01-01T00:04:00Z",
            "future_watch_field": "ignored",
        }
        bad_watch = {
            "pr": {"owner": "owner", "repo": "repo", "number": 0},
            "snapshot": {},
            "review_cursor": "not-a-date",
            "subscribed_at": "2026-01-01T00:00:00+00:00",
        }
        payload = {
            "version": 1,
            "future_root_key": {"nested": True},
            "reviewers": ["Reviewer", " ", "", 123],
            "watches": [bad_watch, good_watch],
        }
        path.write_text(json.dumps(payload), encoding="utf-8")

        with self.assertLogs("ghark", "WARNING") as logs:
            loaded = ghark.store.load_session(self.state_dir, "s-mixed")

        assert loaded is not None
        self.assertEqual(len(logs.output), 1)
        self.assertIn("s-mixed", logs.output[0])
        self.assertEqual(loaded.reviewers, frozenset({"reviewer"}))
        self.assertEqual(len(loaded.watches), 1)
        watch = loaded.watches[0]
        self.assertEqual(watch.pr, ghark.models.PullRequestRef("owner", "repo", 12))
        self.assertIs(watch.snapshot.status, ghark.models.PullRequestStatus.UNKNOWN)
        self.assertIs(watch.snapshot.mergeable, ghark.models.Mergeability.UNKNOWN)
        self.assertIs(watch.snapshot.merge_state, ghark.models.MergeState.UNKNOWN)
        self.assertIs(watch.snapshot.checks, ghark.models.CheckState.UNKNOWN)
        self.assertEqual(watch.cursors.seen_comment_ids, frozenset({5}))
        self.assertEqual(watch.cursors.pending_review_ids, frozenset({9}))

    def test_host_scoped_state_roundtrip_mismatch_legacy_and_snapshot_url(
        self,
    ) -> None:
        cursor = datetime.datetime(2026, 1, 1, 0, 5, tzinfo=datetime.UTC)
        sub_at = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)
        ghe_host = "ghe.example.com"
        ghe_pr = ghark.models.PullRequestRef("corp", "service", 7)
        ghe_watch = ghark.models.WatchState.initial(
            ghe_pr,
            dataclasses.replace(
                _snapshot(), url="https://ghe.example.com/corp/service/pull/7"
            ),
            "c-ghe",
            cursor,
        )

        # Round-trip on GHES normalizes and persists host.
        ghark.store.save_session(
            self.state_dir,
            "s-ghe",
            [ghe_watch],
            frozenset({"reviewer"}),
            host="GHE.Example.com",
        )
        raw = json.loads(ghark.store.state_file(self.state_dir, "s-ghe").read_text())
        self.assertEqual(raw["host"], ghe_host)

        loaded = ghark.store.load_session(self.state_dir, "s-ghe", host=ghe_host)
        assert loaded is not None
        self.assertEqual(loaded.watches, (ghe_watch,))

        # Mismatched host returns None with a warning.
        with self.assertLogs("ghark", "WARNING") as logs:
            self.assertIsNone(
                ghark.store.load_session(
                    self.state_dir, "s-ghe", host=ghark.models.DEFAULT_GITHUB_HOST
                )
            )
        self.assertIn(ghe_host, logs.output[0])

        # Invalid host in envelope warns and returns None.
        bad_host_path = ghark.store.state_file(self.state_dir, "s-bad-host")
        for bad_host in ("https://ghe.example.com", "127.0.0.1", 123, None):
            with self.subTest(bad_host=bad_host):
                bad_host_path.write_text(
                    json.dumps({"version": 1, "host": bad_host, "watches": []}),
                    encoding="utf-8",
                )
                with self.assertLogs("ghark", "WARNING"):
                    self.assertIsNone(
                        ghark.store.load_session(self.state_dir, "s-bad-host")
                    )

        # Legacy v1 file without "host" defaults to github.com and is ignored on GHES.
        legacy_path = ghark.store.state_file(self.state_dir, "s-legacy")
        legacy_entry = {
            "pr": {"owner": "owner", "repo": "repo", "number": 1},
            "snapshot": {
                "status": "OPEN",
                "mergeable": "MERGEABLE",
                "merge_state": "CLEAN",
                "head_oid": "abc",
                "checks": "SUCCESS",
                "title": "Legacy",
                "url": "https://github.com/owner/repo/pull/1",
            },
            "timeline_cursor": "c1",
            "review_cursor": "2026-01-01T00:05:00Z",
            "subscribed_at": "2026-01-01T00:00:00Z",
        }
        legacy_path.write_text(
            json.dumps({"version": 1, "reviewers": [], "watches": [legacy_entry]}),
            encoding="utf-8",
        )
        legacy_loaded = ghark.store.load_session(self.state_dir, "s-legacy")
        assert legacy_loaded is not None
        self.assertEqual(len(legacy_loaded.watches), 1)
        with self.assertLogs("ghark", "WARNING"):
            self.assertIsNone(
                ghark.store.load_session(self.state_dir, "s-legacy", host=ghe_host)
            )

        # Watch with mismatched snapshot.url host is skipped while matching and
        # empty-URL watches are preserved.
        mixed_path = ghark.store.state_file(self.state_dir, "s-url-host")
        mismatched_watch = {
            **legacy_entry,
            "pr": {"owner": "corp", "repo": "service", "number": 1},
            "snapshot": {
                **legacy_entry["snapshot"],
                "url": "https://github.com/corp/service/pull/1",
            },
        }
        matching_watch = {
            **legacy_entry,
            "pr": {"owner": "corp", "repo": "service", "number": 2},
            "snapshot": {
                **legacy_entry["snapshot"],
                "url": "https://ghe.example.com/corp/service/pull/2",
            },
        }
        empty_url_watch = {
            **legacy_entry,
            "pr": {"owner": "corp", "repo": "service", "number": 3},
            "snapshot": {**legacy_entry["snapshot"], "url": ""},
        }
        mixed_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "host": ghe_host,
                    "reviewers": [],
                    "watches": [mismatched_watch, matching_watch, empty_url_watch],
                }
            ),
            encoding="utf-8",
        )
        with self.assertLogs("ghark", "WARNING") as logs:
            mixed = ghark.store.load_session(
                self.state_dir, "s-url-host", host=ghe_host
            )
        assert mixed is not None
        self.assertEqual([w.pr.number for w in mixed.watches], [2, 3])
        self.assertEqual(len(logs.output), 1)
        self.assertIn("corp/service#1", logs.output[0])

        # SessionService persists and restores using its configured host.
        ghe_state = ghark.session.SessionState()
        ghe_state.subscribe(
            ghark.models.WatchState.initial(
                ghe_pr,
                dataclasses.replace(
                    _snapshot(), url="https://ghe.example.com/corp/service/pull/7"
                ),
                "c0",
                sub_at,
            )
        )
        ghe_service = ghark.server.SessionService(
            ghe_state,
            _QuietGitHub(),  # type: ignore[arg-type]
            claude_session="s-svc-host",
            state_dir=self.state_dir,
            host=ghe_host,
        )
        ghe_service._save_change()

        restored_ghe = ghark.session.SessionState()
        self.assertTrue(
            ghark.server.SessionService(
                restored_ghe,
                _QuietGitHub(),  # type: ignore[arg-type]
                claude_session="s-svc-host",
                state_dir=self.state_dir,
                host=ghe_host,
            ).restore()
        )
        self.assertEqual([w.pr for w in restored_ghe.subscriptions()], [ghe_pr])

        wrong_host_state = ghark.session.SessionState()
        with self.assertLogs("ghark", "WARNING"):
            self.assertFalse(
                ghark.server.SessionService(
                    wrong_host_state,
                    _QuietGitHub(),  # type: ignore[arg-type]
                    claude_session="s-svc-host",
                    state_dir=self.state_dir,
                    host=ghark.models.DEFAULT_GITHUB_HOST,
                ).restore()
            )
        self.assertEqual(wrong_host_state.subscriptions(), ())

    def test_snapshot_url_host_validation_and_invalid_host_arg(self) -> None:
        ghe_host = "ghe.example.com"
        base_entry = {
            "pr": {"owner": "corp", "repo": "service", "number": 1},
            "snapshot": {
                "status": "OPEN",
                "mergeable": "MERGEABLE",
                "merge_state": "CLEAN",
                "head_oid": "abc",
                "checks": "SUCCESS",
                "title": "PR",
                "url": "",
            },
            "timeline_cursor": "c1",
            "review_cursor": "2026-01-01T00:05:00Z",
            "subscribed_at": "2026-01-01T00:00:00Z",
        }
        rejected_urls = (
            "https://ghe.example.com:8443/corp/service/pull/1",
            "https://ghe.example.com:notaport/corp/service/pull/1",
            "https://user@ghe.example.com/corp/service/pull/1",
            "https://user:pass@ghe.example.com/corp/service/pull/1",
            "https://ghe.example.com\n/corp/service/pull/1",
            "https://ghe.\nexample.com/corp/service/pull/1",
            "https://ghe.example.com\r/corp/service/pull/1",
            "https://ghe.example.com\t/corp/service/pull/1",
        )
        for bad_url in rejected_urls:
            with self.subTest(bad_url=bad_url):
                self.assertFalse(
                    ghark.store._snapshot_url_matches_host(bad_url, ghe_host)
                )

        self.assertTrue(
            ghark.store._snapshot_url_matches_host(
                "http://GHE.EXAMPLE.COM/corp/service/pull/2", ghe_host
            )
        )

        # Mixed-case envelope host normalizes cleanly; rejected snapshot URLs
        # are skipped while http:// + uppercase host is accepted.
        watches_payload = [
            {
                **base_entry,
                "pr": {"owner": "corp", "repo": "service", "number": idx},
                "snapshot": {**base_entry["snapshot"], "url": url},
            }
            for idx, url in enumerate(
                (*rejected_urls, "http://GHE.EXAMPLE.COM/corp/service/pull/99"),
                start=1,
            )
        ]
        path = ghark.store.state_file(self.state_dir, "s-strict-urls")
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "host": "GHE.Example.COM",
                    "reviewers": [],
                    "watches": watches_payload,
                }
            ),
            encoding="utf-8",
        )
        with self.assertLogs("ghark", "WARNING") as logs:
            loaded = ghark.store.load_session(
                self.state_dir, "s-strict-urls", host="GHE.example.com"
            )
        assert loaded is not None
        self.assertEqual(
            [w.pr.number for w in loaded.watches], [len(rejected_urls) + 1]
        )
        self.assertEqual(len(logs.output), len(rejected_urls))

        # Invalid host argument raises ValueError in save_session and load_session.
        for bad_host in (
            "",
            "https://ghe.example.com",
            "127.0.0.1",
            "ghe.example.com:8443",
        ):
            with self.subTest(bad_host=bad_host):
                with self.assertRaises(ValueError):
                    ghark.store.save_session(
                        self.state_dir, "s-arg", (), frozenset(), host=bad_host
                    )
                with self.assertRaises(ValueError):
                    ghark.store.load_session(self.state_dir, "s-arg", host=bad_host)

    def test_invalid_session_id_raises_value_error(self) -> None:
        for bad in ("", "../escape", "a/b", "a.b", "café", "x" * 129):
            with self.subTest(session=bad):
                with self.assertRaises(ValueError):
                    ghark.store.state_file(self.state_dir, bad)
                with self.assertRaises(ValueError):
                    ghark.store.load_session(self.state_dir, bad)
                with self.assertRaises(ValueError):
                    ghark.store.save_session(self.state_dir, bad, (), frozenset())

    def test_store_hardening_edge_cases_and_staging_cleanup(self) -> None:
        cursor = datetime.datetime(2026, 1, 1, 0, 5, tzinfo=datetime.UTC)
        sub_at = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)

        def base_entry(**overrides: Any) -> dict[str, Any]:
            entry: dict[str, Any] = {
                "pr": {"owner": "owner", "repo": "repo", "number": 1},
                "snapshot": {
                    "status": "OPEN",
                    "mergeable": "MERGEABLE",
                    "merge_state": "CLEAN",
                    "head_oid": "abc",
                    "checks": "SUCCESS",
                    "title": "Title",
                    "url": "https://github.com/owner/repo/pull/1",
                },
                "timeline_cursor": "c1",
                "review_cursor": "2026-01-01T00:05:00+00:00",
                "subscribed_at": "2026-01-01T00:00:00+00:00",
                "seen_comment_ids": [],
                "pending_review_ids": [],
                "updated_at": "",
            }
            entry.update(overrides)
            return entry

        # Malformed entries: OverflowError extreme timestamps, bool PR number,
        # bool seen_comment_ids, naive timestamp, and review_cursor < subscribed_at.
        bad_entries = [
            base_entry(review_cursor="0001-01-01T00:00:00+05:00"),
            base_entry(subscribed_at="9999-12-31T23:59:59-05:00"),
            base_entry(pr={"owner": "owner", "repo": "repo", "number": True}),
            base_entry(seen_comment_ids=[True]),
            base_entry(review_cursor="2026-01-01T00:05:00"),
            base_entry(
                review_cursor="2026-01-01T00:00:00+00:00",
                subscribed_at="2026-01-01T00:05:00+00:00",
            ),
        ]

        # All-malformed non-empty watches returns None so discovery can recover.
        all_bad_path = ghark.store.state_file(self.state_dir, "s-all-bad")
        all_bad_path.write_text(
            json.dumps({"version": 1, "reviewers": [], "watches": bad_entries}),
            encoding="utf-8",
        )
        with self.assertLogs("ghark", "WARNING") as logs:
            self.assertIsNone(ghark.store.load_session(self.state_dir, "s-all-bad"))
        self.assertTrue(
            any("all watch entries were malformed" in line for line in logs.output),
            logs.output,
        )

        # Empty timeline_cursor "" becomes None; duplicate PRs warn and keep first.
        dup_first = base_entry(
            pr={"owner": "Owner", "repo": "Repo", "number": 1},
            timeline_cursor="",
        )
        dup_second = base_entry(
            pr={"owner": "owner", "repo": "repo", "number": 1},
            timeline_cursor="c-second",
        )
        dup_path = ghark.store.state_file(self.state_dir, "s-dup")
        dup_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "reviewers": [],
                    "watches": [dup_first, dup_second, *bad_entries],
                }
            ),
            encoding="utf-8",
        )
        with self.assertLogs("ghark", "WARNING") as logs:
            loaded = ghark.store.load_session(self.state_dir, "s-dup")
        assert loaded is not None
        self.assertEqual(len(loaded.watches), 1)
        self.assertIsNone(loaded.watches[0].cursors.timeline)
        self.assertEqual(str(loaded.watches[0].pr), "Owner/Repo#1")
        self.assertTrue(
            any("duplicate watch entry" in line.lower() for line in logs.output),
            logs.output,
        )

        # save_session() deduplicates watches case-insensitively keeping the first.
        w_upper = ghark.models.WatchState(
            pr=ghark.models.PullRequestRef("Owner", "Repo", 1),
            snapshot=_snapshot(),
            cursors=ghark.models.WatchCursors(
                timeline="c-first",
                review=cursor,
                subscribed_at=sub_at,
            ),
        )
        w_lower = ghark.models.WatchState(
            pr=ghark.models.PullRequestRef("owner", "repo", 1),
            snapshot=_snapshot(),
            cursors=ghark.models.WatchCursors(
                timeline="c-second",
                review=cursor,
                subscribed_at=sub_at,
            ),
        )
        ghark.store.save_session(
            self.state_dir, "s-save-dup", (w_upper, w_lower), frozenset()
        )
        saved_dedup = ghark.store.load_session(self.state_dir, "s-save-dup")
        assert saved_dedup is not None
        self.assertEqual(len(saved_dedup.watches), 1)
        self.assertEqual(saved_dedup.watches[0].cursors.timeline, "c-first")

        # save_session() cleans up its staging .tmp file when os.replace fails.
        with (
            unittest.mock.patch(
                "ghark.wake.os.replace", side_effect=OSError("disk full")
            ),
            self.assertRaises(OSError),
        ):
            ghark.store.save_session(
                self.state_dir, "s-replace-fail", (w_upper,), frozenset()
            )
        leftover_tmp = [p.name for p in self.state_dir.glob("*.tmp")]
        self.assertEqual(leftover_tmp, [])

    def test_commit_on_drain_invariant(self) -> None:
        cursor0 = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)
        cursor1 = datetime.datetime(2026, 1, 1, 0, 5, tzinfo=datetime.UTC)
        pr1 = ghark.models.PullRequestRef("owner", "repo", 1)
        pr2 = ghark.models.PullRequestRef("owner", "repo", 2)
        pr3 = ghark.models.PullRequestRef("owner", "repo", 3)
        pr4 = ghark.models.PullRequestRef("owner", "repo", 4)

        state = ghark.session.SessionState(reviewers=frozenset({"reviewer"}))
        for pr, cur in ((pr1, "c1-init"), (pr2, "c2-init"), (pr4, "c4-init")):
            state.subscribe(
                ghark.models.WatchState.initial(pr, _snapshot(), cur, cursor0)
            )

        # PR #1 gets unread polled activity; cursor advances in _watches only.
        watch1 = state.watch(pr1)
        assert watch1 is not None
        events1 = state.record_poll(
            watch1,
            ghark.models.PollResult(
                snapshot=_snapshot(),
                timeline_cursor="c1-polled",
                review_cursor=cursor1,
                timeline_entries=(
                    ghark.models.CommentDetail(
                        actor="reviewer",
                        body="Please rename.",
                    ),
                ),
                review_comments=(),
            ),
        )
        self.assertEqual(len(events1), 1)
        live_watch1 = state.watch(pr1)
        assert live_watch1 is not None
        self.assertEqual(live_watch1.cursors.timeline, "c1-polled")

        # PR #2 reaches terminal MERGED; removed from _watches, merge event unread.
        watch2 = state.watch(pr2)
        assert watch2 is not None
        merged_snap = dataclasses.replace(
            _snapshot(), status=ghark.models.PullRequestStatus.MERGED
        )
        events2 = state.record_poll(
            watch2,
            ghark.models.PollResult(
                snapshot=merged_snap,
                timeline_cursor="c2-merged",
                review_cursor=cursor1,
                timeline_entries=(),
                review_comments=(),
            ),
        )
        self.assertEqual([e.kind for e in events2], [ghark.models.ActivityKind.MERGED])
        self.assertIsNone(state.watch(pr2))

        # Subscribe PR #3 and unsubscribe PR #4 before draining unread events.
        self.assertTrue(
            state.subscribe(
                ghark.models.WatchState.initial(pr3, _snapshot(), "c3-init", cursor1)
            )
        )
        self.assertTrue(state.unsubscribe(pr4))

        ghark.store.save_session(
            self.state_dir, "s-commit", state.committed_watches(), state.reviewers
        )
        before_drain = ghark.store.load_session(self.state_dir, "s-commit")
        assert before_drain is not None
        saved_before = {watch.pr: watch for watch in before_drain.watches}
        self.assertEqual(set(saved_before), {pr1, pr2, pr3})
        self.assertEqual(saved_before[pr1].cursors.timeline, "c1-init")
        self.assertEqual(saved_before[pr1].cursors.review, cursor0)
        self.assertEqual(saved_before[pr2].cursors.timeline, "c2-init")
        self.assertEqual(saved_before[pr3].cursors.timeline, "c3-init")

        # Draining commits PR #1's advanced cursor and PR #2's terminal removal.
        batch = state.flush_pending()
        self.assertEqual(len(batch.events), 2)
        ghark.store.save_session(
            self.state_dir, "s-commit", state.committed_watches(), state.reviewers
        )
        after_drain = ghark.store.load_session(self.state_dir, "s-commit")
        assert after_drain is not None
        saved_after = {watch.pr: watch for watch in after_drain.watches}
        self.assertEqual(set(saved_after), {pr1, pr3})
        self.assertEqual(saved_after[pr1].cursors.timeline, "c1-polled")
        self.assertEqual(saved_after[pr1].cursors.review, cursor1)
        self.assertEqual(saved_after[pr3].cursors.timeline, "c3-init")

    def test_explicit_reviewers_take_precedence_over_saved_reviewers_on_restore(
        self,
    ) -> None:
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        pr = ghark.models.PullRequestRef("owner", "repo", 1)
        watch = ghark.models.WatchState.initial(pr, _snapshot(), "c1", cursor)

        configured = ghark.session.SessionState(
            reviewers=frozenset({" Explicit ", "", "  "})
        )
        self.assertEqual(configured.reviewers, frozenset({"explicit"}))
        self.assertEqual(configured.restore((watch,), frozenset({"saved"})), 1)
        self.assertEqual(configured.reviewers, frozenset({"explicit"}))

        unconfigured = ghark.session.SessionState()
        self.assertEqual(unconfigured.restore((watch,), frozenset({"Saved"})), 1)
        self.assertEqual(unconfigured.reviewers, frozenset({"saved"}))

    def test_resubscribe_after_terminal_preserves_pre_terminal_checkpoint_until_drain(
        self,
    ) -> None:
        cursor0 = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)
        cursor1 = datetime.datetime(2026, 1, 1, 0, 5, tzinfo=datetime.UTC)
        cursor2 = datetime.datetime(2026, 1, 1, 0, 10, tzinfo=datetime.UTC)
        pr = ghark.models.PullRequestRef("owner", "repo", 1)

        state = ghark.session.SessionState(reviewers=frozenset({"Reviewer"}))
        self.assertEqual(state.reviewers, frozenset({"reviewer"}))
        self.assertFalse(state.has_uncommitted_changes())

        state.subscribe(ghark.models.WatchState.initial(pr, _snapshot(), "c0", cursor0))
        self.assertFalse(state.has_uncommitted_changes())

        # Poll marks PR terminal (CLOSED); removed from live watches, kept in committed.
        watch0 = state.watch(pr)
        assert watch0 is not None
        closed_snap = dataclasses.replace(
            _snapshot(), status=ghark.models.PullRequestStatus.CLOSED
        )
        state.record_poll(
            watch0,
            ghark.models.PollResult(closed_snap, "c1", cursor1, (), ()),
        )
        self.assertIsNone(state.watch(pr))
        self.assertTrue(state.has_uncommitted_changes())

        # Re-subscribing before flush_pending() must keep c0 in committed_watches().
        self.assertTrue(
            state.subscribe(
                ghark.models.WatchState.initial(pr, _snapshot(), "c2", cursor2)
            )
        )
        self.assertTrue(state.has_uncommitted_changes())
        (committed_before,) = state.committed_watches()
        self.assertEqual(committed_before.cursors.timeline, "c0")

        # Draining commits the re-subscribed c2 checkpoint.
        batch = state.flush_pending()
        self.assertEqual(
            [e.kind for e in batch.events], [ghark.models.ActivityKind.CLOSED]
        )
        self.assertFalse(state.has_uncommitted_changes())
        (committed_after,) = state.committed_watches()
        self.assertEqual(committed_after.cursors.timeline, "c2")

    def test_load_rejects_integer_timestamps_and_degrades_non_list_reviewers(
        self,
    ) -> None:
        valid_entry = {
            "pr": {"owner": "owner", "repo": "repo", "number": 1},
            "snapshot": {
                "status": "OPEN",
                "mergeable": "MERGEABLE",
                "merge_state": "CLEAN",
                "head_oid": "abc",
                "checks": "SUCCESS",
                "title": "Title",
                "url": "https://github.com/owner/repo/pull/1",
            },
            "timeline_cursor": "c1",
            "review_cursor": "2026-01-01T00:05:00+00:00",
            "subscribed_at": "2026-01-01T00:00:00+00:00",
            "seen_comment_ids": [],
            "pending_review_ids": [],
            "updated_at": "",
        }
        int_timestamp_entry = {
            **valid_entry,
            "pr": {"owner": "owner", "repo": "repo", "number": 2},
            "review_cursor": 1700000000,
        }
        path = ghark.store.state_file(self.state_dir, "s-int-ts")
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "reviewers": "alice",
                    "watches": [int_timestamp_entry, valid_entry],
                }
            ),
            encoding="utf-8",
        )
        with self.assertLogs("ghark", "WARNING") as logs:
            loaded = ghark.store.load_session(self.state_dir, "s-int-ts")
        assert loaded is not None
        self.assertEqual(loaded.reviewers, frozenset())
        self.assertEqual(
            [watch.pr for watch in loaded.watches],
            [ghark.models.PullRequestRef("owner", "repo", 1)],
        )
        self.assertTrue(
            any("malformed reviewers" in line.lower() for line in logs.output),
            logs.output,
        )
        self.assertTrue(
            any("malformed watch entry" in line.lower() for line in logs.output),
            logs.output,
        )

    def test_load_rejects_numeric_and_date_only_timestamps_and_normalizes_iso_offsets(
        self,
    ) -> None:
        def watch_entry(
            number: int, review_cursor: Any, subscribed_at: Any
        ) -> dict[str, Any]:
            return {
                "pr": {"owner": "owner", "repo": "repo", "number": number},
                "snapshot": {
                    "status": "OPEN",
                    "mergeable": "MERGEABLE",
                    "merge_state": "CLEAN",
                    "head_oid": "abc",
                    "checks": "SUCCESS",
                    "title": "Title",
                    "url": f"https://github.com/owner/repo/pull/{number}",
                },
                "timeline_cursor": "c1",
                "review_cursor": review_cursor,
                "subscribed_at": subscribed_at,
                "seen_comment_ids": [],
                "pending_review_ids": [],
                "updated_at": "",
            }

        bad_timestamps = (
            "1800000000",
            "1900000000.5",
            "-1",
            "1700000000000",
            "2026-01-01",
        )
        bad_entries = [
            watch_entry(i + 1, bad_ts, "2026-01-01T00:00:00Z")
            for i, bad_ts in enumerate(bad_timestamps)
        ] + [
            watch_entry(i + 20, "2026-01-01T00:00:00Z", bad_ts)
            for i, bad_ts in enumerate(bad_timestamps)
        ]

        valid_entries = [
            watch_entry(101, "2026-01-01T00:00:00+05", "2026-01-01T00:00:00+05"),
            watch_entry(102, "2026-01-01T00:00:00+05:30", "2026-01-01T00:00:00+05:30"),
            watch_entry(103, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
        ]

        path = ghark.store.state_file(self.state_dir, "s-ts")
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "reviewers": [],
                    "watches": [*bad_entries, *valid_entries],
                }
            ),
            encoding="utf-8",
        )

        with self.assertLogs("ghark", "WARNING") as logs:
            loaded = ghark.store.load_session(self.state_dir, "s-ts")

        assert loaded is not None
        self.assertEqual(len(logs.output), len(bad_entries))
        self.assertEqual([w.pr.number for w in loaded.watches], [101, 102, 103])
        expected_times = [
            datetime.datetime(2025, 12, 31, 19, 0, tzinfo=datetime.UTC),
            datetime.datetime(2025, 12, 31, 18, 30, tzinfo=datetime.UTC),
            datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC),
        ]
        for watch, expected_utc in zip(loaded.watches, expected_times, strict=True):
            self.assertEqual(watch.cursors.review, expected_utc)
            self.assertEqual(watch.cursors.subscribed_at, expected_utc)
            self.assertIs(watch.cursors.review.tzinfo, datetime.UTC)
            self.assertIs(watch.cursors.subscribed_at.tzinfo, datetime.UTC)

    def test_load_coerces_non_string_enums_and_rejects_bad_types_and_owners(
        self,
    ) -> None:
        def watch_entry(number: int, **overrides: Any) -> dict[str, Any]:
            entry: dict[str, Any] = {
                "pr": {"owner": "owner", "repo": "repo", "number": number},
                "snapshot": {
                    "status": "OPEN",
                    "mergeable": "MERGEABLE",
                    "merge_state": "CLEAN",
                    "head_oid": "abc",
                    "checks": "SUCCESS",
                    "title": "Title",
                    "url": f"https://github.com/owner/repo/pull/{number}",
                },
                "timeline_cursor": "c1",
                "review_cursor": "2026-01-01T00:05:00Z",
                "subscribed_at": "2026-01-01T00:00:00Z",
                "seen_comment_ids": [],
                "pending_review_ids": [],
                "updated_at": "",
            }
            entry.update(overrides)
            return entry

        coerced_int_status = watch_entry(
            1,
            snapshot={
                "status": 123,
                "mergeable": None,
                "merge_state": "CLEAN",
                "head_oid": "abc",
                "checks": "SUCCESS",
                "title": "Int status",
                "url": "https://github.com/owner/repo/pull/1",
            },
        )
        coerced_null_status = watch_entry(
            2,
            snapshot={
                "status": None,
                "mergeable": "MERGEABLE",
                "merge_state": 99,
                "head_oid": "abc",
                "checks": None,
                "title": "Null status",
                "url": "https://github.com/owner/repo/pull/2",
            },
        )
        bad_entries = [
            watch_entry(
                3,
                snapshot={
                    "status": "OPEN",
                    "title": 123,
                },
            ),
            watch_entry(4, timeline_cursor=123),
            watch_entry(5, updated_at=456),
            watch_entry(6, pr={"owner": "bad owner!", "repo": "repo", "number": 6}),
        ]

        path = ghark.store.state_file(self.state_dir, "s-types")
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "reviewers": None,
                    "watches": [coerced_int_status, coerced_null_status, *bad_entries],
                }
            ),
            encoding="utf-8",
        )

        with self.assertLogs("ghark", "WARNING") as logs:
            loaded = ghark.store.load_session(self.state_dir, "s-types")

        assert loaded is not None
        self.assertEqual(loaded.reviewers, frozenset())
        self.assertEqual([w.pr.number for w in loaded.watches], [1, 2])
        self.assertIs(
            loaded.watches[0].snapshot.status, ghark.models.PullRequestStatus.UNKNOWN
        )
        self.assertIs(
            loaded.watches[0].snapshot.mergeable, ghark.models.Mergeability.UNKNOWN
        )
        self.assertIs(
            loaded.watches[1].snapshot.status, ghark.models.PullRequestStatus.UNKNOWN
        )
        self.assertIs(
            loaded.watches[1].snapshot.merge_state, ghark.models.MergeState.UNKNOWN
        )
        self.assertIs(
            loaded.watches[1].snapshot.checks, ghark.models.CheckState.UNKNOWN
        )
        self.assertTrue(
            any("malformed reviewers" in line.lower() for line in logs.output),
            logs.output,
        )
        self.assertEqual(
            sum("malformed watch entry" in line.lower() for line in logs.output),
            len(bad_entries),
        )

    def test_save_session_normalizes_timestamps_to_utc_and_sorts_numerically(
        self,
    ) -> None:
        ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        sub_at = datetime.datetime(2026, 1, 1, 5, 30, tzinfo=ist)
        cursor = datetime.datetime(2026, 1, 1, 5, 35, tzinfo=ist)
        w10 = ghark.models.WatchState(
            pr=ghark.models.PullRequestRef("Owner", "Repo", 10),
            snapshot=_snapshot(),
            cursors=ghark.models.WatchCursors(
                timeline="c10",
                review=cursor,
                subscribed_at=sub_at,
            ),
        )
        w2 = ghark.models.WatchState(
            pr=ghark.models.PullRequestRef("owner", "repo", 2),
            snapshot=_snapshot(),
            cursors=ghark.models.WatchCursors(
                timeline="c2",
                review=cursor,
                subscribed_at=sub_at,
            ),
        )

        ghark.store.save_session(self.state_dir, "s-sort", [w10, w2], frozenset())

        raw = json.loads(ghark.store.state_file(self.state_dir, "s-sort").read_text())
        self.assertEqual([entry["pr"]["number"] for entry in raw["watches"]], [2, 10])
        self.assertEqual(raw["watches"][0]["subscribed_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(raw["watches"][0]["review_cursor"], "2026-01-01T00:05:00Z")

        loaded = ghark.store.load_session(self.state_dir, "s-sort")
        assert loaded is not None
        self.assertEqual([w.pr.number for w in loaded.watches], [2, 10])
        self.assertEqual(
            loaded.watches[0].cursors.subscribed_at,
            datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC),
        )
        self.assertIs(loaded.watches[0].cursors.subscribed_at.tzinfo, datetime.UTC)

    def test_store_and_hook_layer_import_isolation(self) -> None:
        store_script = (
            "import sys, ghark.store; "
            "forbidden = {'graphql_query', 'jinja2', 'typer', 'ghark.cli', "
            "'ghark.gh', 'ghark.gh.gql', 'ghark.gh.client', 'ghark.git', "
            "'ghark.session', 'ghark.server', 'ghark.config', "
            "'httpx', 'anyio', 'mcp'}; "
            "loaded = sorted(forbidden.intersection(sys.modules)); "
            "assert not loaded, loaded"
        )
        subprocess.run([sys.executable, "-c", store_script], check=True, timeout=30)

        hooks_wake_script = (
            "import sys, ghark.hooks, ghark.wake; "
            "forbidden = {'pydantic', 'graphql_query', 'jinja2', 'httpx', 'mcp', "
            "'anyio', 'typer', 'ghark.cli', 'ghark.store', 'ghark.git', 'ghark.gh', "
            "'ghark.gh.client', 'ghark.gh.gql', 'ghark.gh.schema', 'ghark.config', "
            "'ghark.session', 'ghark.server'}; "
            "loaded = sorted(forbidden.intersection(sys.modules)); "
            "assert not loaded, loaded"
        )
        subprocess.run(
            [sys.executable, "-c", hooks_wake_script], check=True, timeout=30
        )

        core_script = (
            "import sys, ghark.models, ghark.session; "
            "forbidden = {'pydantic', 'graphql_query', 'jinja2', 'httpx', 'mcp', "
            "'anyio', 'typer', 'ghark.cli', 'ghark.store', 'ghark.git', 'ghark.gh', "
            "'ghark.gh.client', 'ghark.gh.gql', 'ghark.gh.schema', 'ghark.config', "
            "'ghark.server'}; "
            "loaded = sorted(forbidden.intersection(sys.modules)); "
            "assert not loaded, loaded"
        )
        subprocess.run([sys.executable, "-c", core_script], check=True, timeout=30)
