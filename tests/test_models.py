"""Tests for pure domain primitives, details, snapshots, and host/marker rules."""

import dataclasses
import datetime
import os
import pathlib
import subprocess
import tempfile
import unittest
import unittest.mock
from typing import Any

import httpx
from _helpers import (
    _discovery_responder,
    _event,
    _git,
    _mock_client,
    _pr_payload,
    _snapshot,
)
from mcp.types import (
    CallToolResult,
)

import ghark.channel
import ghark.config
import ghark.discovery
import ghark.gh
import ghark.gh.client
import ghark.git
import ghark.models
import ghark.server
import ghark.session


class PullRequestReferenceTests(unittest.TestCase):
    def test_parse_reference_and_url(self) -> None:
        expected = ghark.models.PullRequestRef("owner", "repo", 12)
        self.assertEqual(
            ghark.models.PullRequestRef.from_input("owner/repo#12"), expected
        )
        self.assertEqual(
            ghark.models.PullRequestRef.from_input(
                "https://github.com/owner/repo/pull/12"
            ),
            expected,
        )
        for url in (
            "https://github.com/owner/repo/pull/12/files",
            "https://github.com/owner/repo/pull/12/files?w=1#diff-abc",
            "https://github.com/owner/repo/pull/12/commits",
            "https://github.com/owner/repo/pull/12/commits/0123abcd",
            "https://github.com/owner/repo/pull/12/checks",
            "https://github.com/owner/repo/pull/12#issuecomment-123",
            "https://github.com/owner/repo/pull/12#pullrequestreview-456",
            "https://github.com/owner/repo/pull/12#discussion_r789",
            "https://github.com/owner/repo/pull/12/?foo=1#issuecomment-123",
        ):
            with self.subTest(url=url):
                self.assertEqual(ghark.models.PullRequestRef.from_input(url), expected)

    def test_identity_is_case_insensitive_while_preserving_display(self) -> None:
        upper = ghark.models.PullRequestRef("Owner", "Repo", 12)
        lower = ghark.models.PullRequestRef("owner", "repo", 12)
        self.assertEqual(upper, lower)
        self.assertEqual(hash(upper), hash(lower))
        self.assertEqual(str(upper), "Owner/Repo#12")

        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        state = ghark.session.SessionState()
        self.assertTrue(
            state.subscribe(
                ghark.models.WatchState.initial(upper, _snapshot(), None, cursor)
            )
        )
        self.assertFalse(
            state.subscribe(
                ghark.models.WatchState.initial(lower, _snapshot(), None, cursor)
            )
        )
        self.assertIsNotNone(state.watch(lower))
        self.assertTrue(state.unsubscribe(lower))
        self.assertIsNone(state.watch(upper))

    def test_reject_invalid_reference(self) -> None:
        for bad in (
            "https://example.com/owner/repo/pull/12",
            "https://github.com/owner/repo/pull/12/unknown",
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ghark.models.PullRequestRef.from_input(bad)

    def test_sort_key_orders_case_insensitively_and_numerically(self) -> None:
        prs = [
            ghark.models.PullRequestRef("Owner", "repo", 10),
            ghark.models.PullRequestRef("owner", "Repo", 2),
            ghark.models.PullRequestRef("alpha", "repo", 100),
            ghark.models.PullRequestRef("Owner", "alpha", 1),
        ]
        ordered = sorted(prs, key=lambda pr: pr.sort_key)
        self.assertEqual(
            [str(pr) for pr in ordered],
            [
                "alpha/repo#100",
                "Owner/alpha#1",
                "owner/Repo#2",
                "Owner/repo#10",
            ],
        )

    def test_reject_invalid_direct_reference(self) -> None:
        with self.assertRaises(ValueError):
            ghark.models.PullRequestRef("owner", "repo", 0)


class DomainRecordTests(unittest.TestCase):
    def test_typed_details_validate_fields_and_format_at_output_edge(self) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        snapshot = _snapshot()

        checks = ghark.models.ChecksDetail(
            ghark.models.CheckState.PENDING, ghark.models.CheckState.FAILURE
        )
        self.assertEqual(checks.kind, ghark.models.ActivityKind.CHECKS)
        self.assertEqual(
            ghark.models.ActivityEvent(pr, snapshot, checks).summary,
            "Checks: PENDING → FAILURE",
        )

        mergeability = ghark.models.MergeabilityDetail(
            ghark.models.Mergeability.CONFLICTING, ghark.models.MergeState.DIRTY
        )
        self.assertEqual(mergeability.kind, ghark.models.ActivityKind.MERGEABILITY)
        self.assertEqual(
            ghark.models.ActivityEvent(pr, snapshot, mergeability).summary,
            "Merge state: CONFLICTING, DIRTY",
        )

        lifecycle = ghark.models.LifecycleDetail(
            ghark.models.ActivityKind.MERGED, "alice"
        )
        lifecycle_event = ghark.models.ActivityEvent(pr, snapshot, lifecycle)
        self.assertEqual(lifecycle_event.kind, ghark.models.ActivityKind.MERGED)
        self.assertEqual(lifecycle_event.actor, "alice")
        self.assertEqual(lifecycle_event.summary, "Pull request merged")

        self.assertEqual(
            ghark.models.ActivityEvent(
                pr, snapshot, ghark.models.CommitDetail()
            ).summary,
            "New commit",
        )
        self.assertEqual(
            ghark.models.ActivityEvent(
                pr, snapshot, ghark.models.CommitDetail(details_available=False)
            ).summary,
            "Pull request head changed; commit details unavailable",
        )

        with self.assertRaises(TypeError):
            ghark.models.ReviewDetail(state="APPROVED")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            ghark.models.ChecksDetail(
                "PENDING",  # type: ignore[arg-type]
                ghark.models.CheckState.FAILURE,
            )
        with self.assertRaises(TypeError):
            ghark.models.MergeabilityDetail(
                "CONFLICTING",  # type: ignore[arg-type]
                ghark.models.MergeState.DIRTY,
            )
        with self.assertRaises(ValueError):
            ghark.models.LifecycleDetail(ghark.models.ActivityKind.COMMENT)
        with self.assertRaises(ValueError):
            ghark.models.ThreadCommentDetail(comment_id=0)
        with self.assertRaises(ValueError):
            ghark.models.ThreadCommentDetail(comment_id=True)
        with self.assertRaises(TypeError):
            ghark.models.ActivityEvent(pr, snapshot, "not-a-detail")  # type: ignore[arg-type]

    def test_normalize_reviewers_trims_lowercases_and_deduplicates(self) -> None:
        self.assertEqual(
            ghark.models.normalize_reviewers([" Alice ", "BOB", "", "   ", "alice"]),
            frozenset({"alice", "bob"}),
        )
        self.assertEqual(ghark.models.normalize_reviewers(()), frozenset())

    def test_merged_snapshot_suppresses_close_and_reports_merge(self) -> None:
        previous = _snapshot()
        current = dataclasses.replace(
            previous, status=ghark.models.PullRequestStatus.MERGED
        )

        changes = current.changes_from(
            previous,
            (ghark.models.LifecycleDetail(ghark.models.ActivityKind.CLOSED),),
        )

        self.assertEqual(
            changes,
            (ghark.models.LifecycleDetail(ghark.models.ActivityKind.MERGED),),
        )
        self.assertEqual(current.changes_from(current, ()), ())

    def test_timeline_kind_deduplicates_status_change(self) -> None:
        previous = _snapshot()
        current = dataclasses.replace(
            previous, status=ghark.models.PullRequestStatus.MERGED
        )

        changes = current.changes_from(
            previous,
            (ghark.models.LifecycleDetail(ghark.models.ActivityKind.MERGED),),
        )

        self.assertEqual(changes, ())

    def test_reopened_status_change_has_reopened_kind(self) -> None:
        previous = dataclasses.replace(
            _snapshot(), status=ghark.models.PullRequestStatus.CLOSED
        )

        changes = dataclasses.replace(
            previous, status=ghark.models.PullRequestStatus.OPEN
        ).changes_from(previous, ())

        self.assertEqual(
            changes,
            (ghark.models.LifecycleDetail(ghark.models.ActivityKind.REOPENED),),
        )

    def test_head_change_without_commit_timeline_emits_unavailable_commit_detail(
        self,
    ) -> None:
        previous = _snapshot()
        updated = dataclasses.replace(previous, head_oid="def456")

        changes = updated.changes_from(previous, ())

        self.assertEqual(
            changes,
            (ghark.models.CommitDetail(details_available=False),),
        )
        event = ghark.models.ActivityEvent(
            ghark.models.PullRequestRef("owner", "repo", 12), updated, changes[0]
        )
        self.assertEqual(
            event.summary, "Pull request head changed; commit details unavailable"
        )

    def test_channel_message_batches_events_by_pr(self) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        events = (
            ghark.models.ActivityEvent(
                pr,
                _snapshot(),
                ghark.models.ReviewDetail(
                    actor="alice", state=ghark.models.ReviewState.APPROVED
                ),
            ),
            ghark.models.ActivityEvent(
                pr,
                _snapshot(),
                ghark.models.CommentDetail(body="looks good"),
            ),
        )

        (message,) = ghark.channel.ChannelMessage.from_events(events)

        self.assertEqual(message.event_count, 2)
        self.assertIn(
            "review: APPROVED (by alice); comment: looks good", message.content
        )

    def test_event_summary_is_compact_at_the_boundary(self) -> None:
        event = ghark.models.ActivityEvent(
            ghark.models.PullRequestRef("owner", "repo", 12),
            _snapshot(),
            ghark.models.CommentDetail(body="  " + "long " * 50 + "  "),
        )

        self.assertEqual(len(event.summary), 180)
        self.assertEqual(event.as_dict()["summary"], event.summary)

    def test_snapshot_requires_status_enums(self) -> None:
        with self.assertRaises(TypeError):
            dataclasses.replace(_snapshot(), status="MERGED")

    def test_transient_unknown_mergeability_is_suppressed(self) -> None:
        previous = _snapshot()
        unknown = dataclasses.replace(
            previous,
            mergeable=ghark.models.Mergeability.UNKNOWN,
            merge_state=ghark.models.MergeState.UNKNOWN,
        )
        conflicting = dataclasses.replace(
            previous,
            mergeable=ghark.models.Mergeability.CONFLICTING,
            merge_state=ghark.models.MergeState.DIRTY,
        )

        self.assertEqual(unknown.changes_from(previous, ()), ())
        self.assertEqual(
            conflicting.changes_from(unknown, ()),
            (
                ghark.models.MergeabilityDetail(
                    ghark.models.Mergeability.CONFLICTING,
                    ghark.models.MergeState.DIRTY,
                ),
            ),
        )

    def test_bound_diff_hunk_preserves_hunks_within_limits(self) -> None:
        self.assertEqual(ghark.models.bound_diff_hunk(""), "")
        exact_lines = "\n".join(f"line {i}" for i in range(20))
        self.assertEqual(ghark.models.bound_diff_hunk(exact_lines), exact_lines)
        exact_chars = "x" * 2_000
        self.assertEqual(ghark.models.bound_diff_hunk(exact_chars), exact_chars)

    def test_bound_diff_hunk_keeps_trailing_lines(self) -> None:
        hunk = "\n".join(f"line {i}" for i in range(1, 31))

        bounded = ghark.models.bound_diff_hunk(hunk)

        expected = "…\n" + "\n".join(f"line {i}" for i in range(11, 31))
        self.assertEqual(bounded, expected)
        self.assertEqual(len(bounded.splitlines()), 21)

    def test_bound_diff_hunk_keeps_trailing_chars(self) -> None:
        hunk = "a" * 500 + "b" * 2_000

        bounded = ghark.models.bound_diff_hunk(hunk)

        self.assertEqual(len(bounded), 2_000)
        self.assertTrue(bounded.startswith("…"))
        self.assertEqual(bounded[1:], hunk[-1_999:])

        # Line trimming followed by char trimming keeps only the trailing chars.
        many_long_lines = "\n".join(f"{i:02d}:" + ("z" * 150) for i in range(25))
        bounded_both = ghark.models.bound_diff_hunk(many_long_lines)
        self.assertEqual(len(bounded_both), 2_000)
        self.assertTrue(bounded_both.startswith("…"))
        self.assertTrue(bounded_both.endswith("24:" + ("z" * 150)))

        # Exact max_chars when lines were also truncated preserves "…\n".
        exact_tail = "\n".join(f"line {i:02d}" for i in range(1, 5))  # 31 chars
        exact_hunk = "header\n" + exact_tail
        bounded_exact = ghark.models.bound_diff_hunk(
            exact_hunk, max_lines=4, max_chars=len(exact_tail)
        )
        self.assertEqual(len(bounded_exact), len(exact_tail))
        self.assertTrue(bounded_exact.startswith("…\n"))
        self.assertEqual(bounded_exact, "…\n" + exact_tail[-(len(exact_tail) - 2) :])

    def test_bound_diff_hunk_rejects_non_positive_bounds(self) -> None:
        with self.assertRaises(ValueError):
            ghark.models.bound_diff_hunk("a", max_lines=0)
        with self.assertRaises(ValueError):
            ghark.models.bound_diff_hunk("a", max_chars=0)

    def test_bound_body_preserves_multiline_text_within_limits(self) -> None:
        self.assertEqual(ghark.models.bound_body(""), "")
        markdown = "Please try:\n\n```python\n    def f():\n        return 1\n```\n"
        self.assertEqual(ghark.models.bound_body(markdown), markdown)
        exact = "x" * ghark.models.MAX_BODY_CHARS
        self.assertEqual(ghark.models.bound_body(exact), exact)

    def test_bound_body_truncates_over_limit_with_note(self) -> None:
        text = "a" * (ghark.models.MAX_BODY_CHARS + 50)

        bounded = ghark.models.bound_body(text)

        self.assertEqual(len(bounded), ghark.models.MAX_BODY_CHARS)
        self.assertTrue(bounded.endswith("\n… [truncated]"))
        self.assertEqual(
            bounded[: -len("\n… [truncated]")],
            text[: ghark.models.MAX_BODY_CHARS - len("\n… [truncated]")],
        )

        custom = ghark.models.bound_body("0123456789abcdef0123", max_chars=18)
        self.assertEqual(custom, "0123\n… [truncated]")
        self.assertEqual(len(custom), 18)

    def test_bound_body_handles_tiny_limits_and_rejects_non_positive(self) -> None:
        for limit, expected in (
            (1, "…"),
            (2, "a…"),
            (14, "abcdefghijklm…"),
            (15, "a\n… [truncated]"),
        ):
            with self.subTest(limit=limit):
                result = ghark.models.bound_body(
                    "abcdefghijklmnopqrstuvwxyz", max_chars=limit
                )
                self.assertEqual(result, expected)
                self.assertLessEqual(len(result), limit)

        for bad in (0, -1):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ghark.models.bound_body("abc", max_chars=bad)

    def test_thread_comment_as_dict_is_rich_while_channel_message_stays_compact(
        self,
    ) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        long_body = (
            "Please simplify this loop:\n\n"
            "```python\n"
            "    for item in items:\n"
            "        process(item)\n"
            "```\n\n" + ("Extra context explaining why this matters. " * 6)
        )
        long_hunk = "\n".join(f"+line {i}" for i in range(1, 30))
        comment = ghark.models.ThreadCommentDetail(
            comment_id=42,
            body=long_body,
            actor="reviewer",
            review_id=99,
            path="ghark/models.py",
            line=88,
            diff_hunk=long_hunk,
            in_reply_to_id=17,
            url="https://github.com/owner/repo/pull/12#discussion_r42",
        )

        event = ghark.models.ActivityEvent(
            pr,
            _snapshot(),
            comment.bounded(),
            timestamp=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
        ).for_reviewers(frozenset({"reviewer"}))
        payload = event.as_dict()
        (message,) = ghark.channel.ChannelMessage.from_events((event,))

        self.assertEqual(payload["kind"], ghark.models.ActivityKind.THREAD_COMMENT)
        self.assertEqual(payload["body"], long_body)
        self.assertEqual(payload["comment_id"], 42)
        self.assertEqual(payload["in_reply_to_id"], 17)
        self.assertEqual(payload["review_id"], 99)
        self.assertEqual(payload["path"], "ghark/models.py")
        self.assertEqual(payload["line"], 88)
        self.assertEqual(payload["diff_hunk"], ghark.models.bound_diff_hunk(long_hunk))
        self.assertEqual(
            payload["comment_url"],
            "https://github.com/owner/repo/pull/12#discussion_r42",
        )
        self.assertTrue(payload["actionable"])
        self.assertEqual(payload["wake_triggers"], ["review"])
        self.assertEqual(payload["timestamp"], "2026-01-01T00:00:00Z")
        self.assertNotIn("created_at", payload)
        self.assertNotIn("review_state", payload)
        self.assertNotIn("failed_checks", payload)

        self.assertEqual(len(event.summary), 180)
        self.assertIn(event.summary, message.content)
        self.assertNotIn("+line 29", message.content)
        self.assertNotIn("ghark/models.py", message.content)
        self.assertNotIn(long_body, message.content)

    def test_thread_comment_rejects_bad_id_or_naive_created_at(self) -> None:
        for bad_id in (0, -1, True, False):
            with self.subTest(comment_id=bad_id), self.assertRaises(ValueError):
                ghark.models.ThreadCommentDetail(
                    comment_id=bad_id, body="note", actor="alice"
                )
        comment = ghark.models.ThreadCommentDetail(
            comment_id=1, body="note", actor="alice"
        )
        with self.assertRaises(ValueError):
            ghark.models.ObservedReviewComment(
                comment=comment,
                created_at=datetime.datetime(2026, 1, 1),
            )
        with self.assertRaises(ValueError):
            ghark.models.ObservedReviewComment(
                comment=comment,
                created_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
                updated_at=datetime.datetime(2026, 1, 2),
            )
        edited = comment.as_edited()
        self.assertIsInstance(edited, ghark.models.CommentEditedDetail)
        self.assertEqual(edited.kind, ghark.models.ActivityKind.COMMENT_EDITED)

    def test_review_and_comment_as_dict_fields(self) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        snapshot = _snapshot()

        review_with_body = ghark.models.ActivityEvent.from_timeline(
            pr,
            snapshot,
            ghark.models.ReviewDetail(
                actor="reviewer",
                state=ghark.models.ReviewState.CHANGES_REQUESTED,
                body="Fix the edge case.\n\nSee tests.",
                url="https://github.com/owner/repo/pull/12#pullrequestreview-1",
            ),
        ).for_reviewers(frozenset({"reviewer"}))
        self.assertEqual(
            review_with_body.as_dict(),
            {
                "pr": "owner/repo#12",
                "url": snapshot.url,
                "title": snapshot.title,
                "kind": ghark.models.ActivityKind.REVIEW,
                "summary": "CHANGES_REQUESTED: Fix the edge case. See tests.",
                "actor": "reviewer",
                "actionable": True,
                "wake_triggers": [ghark.models.WakeTrigger.REVIEW],
                "body": "Fix the edge case.\n\nSee tests.",
                "comment_url": "https://github.com/owner/repo/pull/12#pullrequestreview-1",
                "review_state": ghark.models.ReviewState.CHANGES_REQUESTED,
            },
        )

        bare_review = ghark.models.ActivityEvent.from_timeline(
            pr,
            snapshot,
            ghark.models.ReviewDetail(
                actor="reviewer",
                state=ghark.models.ReviewState.APPROVED,
                url="https://github.com/owner/repo/pull/12#pullrequestreview-2",
            ),
        ).for_reviewers(frozenset({"reviewer"}))
        bare_payload = bare_review.as_dict()
        self.assertEqual(bare_payload["review_state"], "APPROVED")
        self.assertEqual(
            bare_payload["comment_url"],
            "https://github.com/owner/repo/pull/12#pullrequestreview-2",
        )
        self.assertNotIn("body", bare_payload)
        self.assertFalse(bare_payload["actionable"])

        default_state_review = ghark.models.ActivityEvent(
            pr,
            snapshot,
            ghark.models.ReviewDetail(actor="alice", body="Looks good"),
        )
        assert isinstance(default_state_review.detail, ghark.models.ReviewDetail)
        self.assertEqual(default_state_review.detail.body, "Looks good")
        self.assertEqual(
            default_state_review.detail.state, ghark.models.ReviewState.REVIEWED
        )

        comment = ghark.models.ActivityEvent.from_timeline(
            pr,
            snapshot,
            ghark.models.CommentDetail(
                actor="reviewer",
                body="Line 1\n\nLine 2",
                url="https://github.com/owner/repo/pull/12#issuecomment-5",
            ),
        ).for_reviewers(frozenset({"reviewer"}))
        self.assertEqual(
            comment.as_dict(),
            {
                "pr": "owner/repo#12",
                "url": snapshot.url,
                "title": snapshot.title,
                "kind": ghark.models.ActivityKind.COMMENT,
                "summary": "Line 1 Line 2",
                "actor": "reviewer",
                "actionable": True,
                "wake_triggers": [ghark.models.WakeTrigger.REVIEW],
                "body": "Line 1\n\nLine 2",
                "comment_url": "https://github.com/owner/repo/pull/12#issuecomment-5",
            },
        )

    def test_checks_and_non_body_events_as_dict(self) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        failures = (
            ghark.models.CheckFailure(
                "unit-tests",
                "FAILURE",
                "https://github.com/owner/repo/actions/runs/1",
            ),
            ghark.models.CheckFailure("lint", "TIMED_OUT"),
        )
        failing_snapshot = dataclasses.replace(
            _snapshot(),
            checks=ghark.models.CheckState.FAILURE,
        )

        failed_event = ghark.models.ActivityEvent(
            pr,
            failing_snapshot,
            ghark.models.ChecksDetail(
                ghark.models.CheckState.PENDING,
                ghark.models.CheckState.FAILURE,
                failed_checks=failures,
            ),
        )
        self.assertEqual(
            failed_event.as_dict(),
            {
                "pr": "owner/repo#12",
                "url": failing_snapshot.url,
                "title": failing_snapshot.title,
                "kind": ghark.models.ActivityKind.CHECKS,
                "summary": "Checks: PENDING → FAILURE",
                "actor": "",
                "actionable": False,
                "wake_triggers": [],
                "failed_checks": [
                    {
                        "name": "unit-tests",
                        "conclusion": "FAILURE",
                        "url": "https://github.com/owner/repo/actions/runs/1",
                    },
                    {"name": "lint", "conclusion": "TIMED_OUT"},
                ],
            },
        )

        passing_event = ghark.models.ActivityEvent(
            pr,
            _snapshot(),
            ghark.models.ChecksDetail(
                ghark.models.CheckState.FAILURE, ghark.models.CheckState.SUCCESS
            ),
        )
        base_keys = {
            "pr",
            "url",
            "title",
            "kind",
            "summary",
            "actor",
            "actionable",
            "wake_triggers",
        }
        self.assertEqual(set(passing_event.as_dict()), base_keys)

        # Non-CHECKS changes and non-body timeline events omit optional fields.
        mergeability_event = ghark.models.ActivityEvent(
            pr,
            failing_snapshot,
            ghark.models.MergeabilityDetail(
                ghark.models.Mergeability.CONFLICTING, ghark.models.MergeState.DIRTY
            ),
        )
        self.assertEqual(set(mergeability_event.as_dict()), base_keys)

        for detail in (
            ghark.models.CommitDetail("Add feature", "alice"),
            ghark.models.LifecycleDetail(ghark.models.ActivityKind.MERGED, "alice"),
            ghark.models.LifecycleDetail(ghark.models.ActivityKind.CLOSED, "alice"),
        ):
            with self.subTest(kind=detail.kind):
                event = ghark.models.ActivityEvent.from_timeline(
                    pr, _snapshot(), detail
                )
                self.assertEqual(set(event.as_dict()), base_keys)

    def test_has_agent_signature(self) -> None:
        sig = "🤖 Generated with [Claude Code](https://claude.com/claude-code)"
        self.assertTrue(ghark.models.contains_agent_signature(f"> {sig}\n\nFixed."))
        self.assertTrue(ghark.models.contains_agent_signature(sig.upper()))
        self.assertFalse(ghark.models.contains_agent_signature("Fixed."))
        for signed in (
            f"Fixed.\n\n{sig}",
            f"Fixed.\n\n{sig.upper()}",
            f"Fixed.\n\n{sig}\n\n   \n",
            f"Fixed.\n\n{sig}\n> trailing quote\n",
            f"> {sig}\n\nFixed.\n\n{sig}",
        ):
            with self.subTest(signed=signed):
                self.assertTrue(ghark.models.has_agent_signature(signed))

        for unsigned in (
            "",
            "   \n\t\n",
            "Fixed.",
            f"> {sig}",
            f"> {sig}\n\nFixed.",
            f"Fixed.\n\n{sig}\n\nOne more unsigned line.",
            "Why does has_agent_signature match Generated with [Claude Code]?",
            'Please tighten the "Generated with [Claude Code]" substring check.',
            "Check <!-- ghark:agent --> handling in primitives.py.",
        ):
            with self.subTest(unsigned=unsigned):
                self.assertFalse(ghark.models.has_agent_signature(unsigned))


class ReviewerRequestTests(unittest.TestCase):
    REVIEWERS = frozenset({"reviewer"})

    def test_reviewer_comment_is_actionable(self) -> None:
        self.assertTrue(_event("COMMENT", "Rename this.", "Reviewer").actionable)

    def test_other_actor_is_not_actionable(self) -> None:
        self.assertFalse(_event("COMMENT", "Rename this.", "stranger").actionable)

    def test_signed_comment_is_not_actionable(self) -> None:
        body = "Renamed.\n\n🤖 Generated with [Claude Code](https://claude.com/claude-code)"
        self.assertFalse(_event("THREAD_COMMENT", body, "reviewer").actionable)
        self.assertFalse(
            _event("REVIEW", body, "reviewer", review_state="COMMENTED").actionable
        )

    def test_long_signed_comment_is_not_actionable_and_is_bounded(self) -> None:
        prefix = "Detail line.\n" * 800
        self.assertGreater(len(prefix), ghark.models.MAX_BODY_CHARS)
        signed = (
            f"{prefix}\n🤖 Generated with [Claude Code](https://claude.com/claude-code)"
        )

        signed_event = _event("COMMENT", signed, "reviewer")
        self.assertFalse(signed_event.actionable)
        self.assertFalse(signed_event.for_reviewers(self.REVIEWERS).actionable)
        assert isinstance(signed_event.detail, ghark.models.CommentDetail)
        self.assertLessEqual(len(signed_event.detail.body), ghark.models.MAX_BODY_CHARS)
        self.assertTrue(signed_event.detail.body.endswith("\n… [truncated]"))

        signed_thread = _event("THREAD_COMMENT", signed, "reviewer")
        self.assertFalse(signed_thread.actionable)
        self.assertFalse(signed_thread.for_reviewers(self.REVIEWERS).actionable)
        assert isinstance(signed_thread.detail, ghark.models.ThreadCommentDetail)
        self.assertLessEqual(
            len(signed_thread.detail.body), ghark.models.MAX_BODY_CHARS
        )
        self.assertTrue(signed_thread.detail.body.endswith("\n… [truncated]"))

        unsigned_event = _event("COMMENT", prefix, "reviewer")
        self.assertTrue(unsigned_event.actionable)
        assert isinstance(unsigned_event.detail, ghark.models.CommentDetail)
        self.assertLessEqual(
            len(unsigned_event.detail.body), ghark.models.MAX_BODY_CHARS
        )
        self.assertTrue(unsigned_event.detail.body.endswith("\n… [truncated]"))

        # Review bodies near MAX_BODY_CHARS are not truncated by review_state prefix.
        near_limit = "x" * 7_990
        review_event = _event(
            "REVIEW", near_limit, "reviewer", review_state="CHANGES_REQUESTED"
        )
        self.assertTrue(review_event.actionable)
        assert isinstance(review_event.detail, ghark.models.ReviewDetail)
        self.assertEqual(review_event.detail.body, near_limit)
        self.assertEqual(review_event.as_dict()["body"], near_limit)

    def test_reviewer_quoting_signed_comment_is_still_actionable(self) -> None:
        quoted_above = (
            "> Renamed.\n"
            "> \n"
            "> 🤖 Generated with [Claude Code](https://claude.com/claude-code)\n\n"
            "Actually, keep the original name."
        )
        quoted_below = (
            "Please revert this.\n\n"
            "> Renamed.\n"
            "> 🤖 Generated with [Claude Code](https://claude.com/claude-code)"
        )
        quoted_line_one = (
            "> 🤖 Generated with [Claude Code](https://claude.com/claude-code)"
        )
        self.assertTrue(_event("COMMENT", quoted_above, "reviewer").actionable)
        self.assertTrue(_event("COMMENT", quoted_below, "reviewer").actionable)
        self.assertTrue(
            _event(
                "REVIEW", quoted_line_one, "reviewer", review_state="COMMENTED"
            ).actionable
        )

    def test_bare_approval_and_dismissed_reviews_are_not_actionable(self) -> None:
        self.assertFalse(
            _event("REVIEW", "", "reviewer", review_state="APPROVED").actionable
        )
        blank_approval = _event("REVIEW", "   ", "reviewer", review_state="APPROVED")
        self.assertFalse(blank_approval.actionable)
        self.assertNotIn("body", blank_approval.as_dict())
        self.assertEqual(blank_approval.summary, "APPROVED")

        self.assertFalse(
            _event("REVIEW", "", "reviewer", review_state="DISMISSED").actionable
        )
        self.assertFalse(
            _event(
                "REVIEW", "Follow up here.", "reviewer", review_state="DISMISSED"
            ).actionable
        )
        self.assertTrue(
            _event(
                "REVIEW", "", "reviewer", review_state="CHANGES_REQUESTED"
            ).actionable
        )

    def test_status_change_is_not_actionable(self) -> None:
        self.assertFalse(_event("CHECKS").actionable)

    def test_pending_review_is_not_reported(self) -> None:
        entries = ghark.gh.gql_parse_timeline(
            [
                {"__typename": "PullRequestReview", "state": "PENDING", "body": ""},
                {"__typename": "PullRequestReview", "state": "COMMENTED", "body": "x"},
            ]
        )

        self.assertEqual(
            entries,
            (
                ghark.models.ReviewDetail(
                    state=ghark.models.ReviewState.COMMENTED,
                    body="x",
                ),
            ),
        )


class AgentMarkerAndEnterpriseHostTests(unittest.IsolatedAsyncioTestCase):
    def test_agent_marker_signature_predicates(self) -> None:
        marker = ghark.models.AGENT_MARKER
        self.assertEqual(marker, "<!-- ghark:agent -->")
        self.assertTrue(ghark.models.contains_agent_signature(f"> {marker}\n\nFixed."))
        self.assertTrue(ghark.models.contains_agent_signature("<!-- GHARK:AGENT -->"))
        self.assertFalse(ghark.models.contains_agent_signature("<!-- ghark:other -->"))

        for signed in (
            f"Fixed.\n\n{marker}",
            f"Fixed. {marker}",
            f"Fixed.\n\n{marker.upper()}\n  \n",
            f"Fixed.\n\n{marker}\n> quoted trailing line\n",
            f"> {marker}\n\nFixed.\n\n{marker}",
        ):
            with self.subTest(signed=signed):
                self.assertTrue(ghark.models.has_agent_signature(signed))

        for unsigned in (
            "",
            "Fixed.",
            f"> {marker}",
            f"> {marker}\n\nFixed.",
            f"Fixed.\n\n{marker}\n\nUnsigned follow-up.",
        ):
            with self.subTest(unsigned=unsigned):
                self.assertFalse(ghark.models.has_agent_signature(unsigned))

    def test_agent_marker_suppresses_actionable_and_wake_triggers(self) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        snap = _snapshot()
        reviewers = frozenset({"reviewer"})
        all_triggers = frozenset(ghark.models.WakeTrigger)
        marker = ghark.models.AGENT_MARKER

        signed_events = (
            ghark.models.ActivityEvent.from_timeline(
                pr,
                snap,
                ghark.models.CommentDetail(actor="reviewer", body=f"Done.\n\n{marker}"),
            ),
            ghark.models.ActivityEvent.from_timeline(
                pr,
                snap,
                ghark.models.ReviewDetail(
                    actor="reviewer",
                    state=ghark.models.ReviewState.CHANGES_REQUESTED,
                    body=f"Reply. {marker}",
                ),
            ),
            ghark.models.ActivityEvent.from_timeline(
                pr,
                snap,
                ghark.models.ReviewDetail(
                    actor="reviewer",
                    state=ghark.models.ReviewState.APPROVED,
                    body=f"Self approval\n\n{marker.upper()}",
                ),
            ),
            ghark.models.ActivityEvent(
                pr,
                snap,
                ghark.models.ThreadCommentDetail(
                    comment_id=10,
                    actor="reviewer",
                    body=f"Fixed inline.\n\n{marker}",
                ).bounded(),
            ),
            ghark.models.ActivityEvent(
                pr,
                snap,
                ghark.models.CommentEditedDetail(
                    comment_id=11,
                    actor="reviewer",
                    body=f"Edited inline.\n\n{marker}",
                ).bounded(),
            ),
        )
        for event in signed_events:
            with self.subTest(kind=event.kind):
                checked = event.for_reviewers(reviewers, all_triggers)
                self.assertFalse(checked.actionable)
                self.assertEqual(checked.wake_triggers, frozenset())

        quoted_reply = ghark.models.ActivityEvent.from_timeline(
            pr,
            snap,
            ghark.models.CommentDetail(
                actor="reviewer", body=f"> {marker}\n\nPlease fix this too."
            ),
        ).for_reviewers(reviewers, all_triggers)
        self.assertTrue(quoted_reply.actionable)
        self.assertEqual(quoted_reply.wake_triggers, {ghark.models.WakeTrigger.REVIEW})

        self.assertIn(marker, ghark.server.SERVER_INSTRUCTIONS)
        self.assertIn(ghark.models.CLAUDE_SIGNATURE, ghark.server.SERVER_INSTRUCTIONS)

    def test_validate_github_host(self) -> None:
        validate = ghark.models.validate_github_host
        self.assertEqual(validate("github.com"), "github.com")
        self.assertEqual(validate("  GHE.Example.COM  "), "ghe.example.com")
        self.assertEqual(validate("a.b"), "a.b")
        self.assertEqual(
            validate("sub-1.corp-2.example.co.uk"), "sub-1.corp-2.example.co.uk"
        )
        self.assertEqual(validate("foo.xn--p1ai"), "foo.xn--p1ai")
        max_label = "a" * 63
        self.assertEqual(validate(f"{max_label}.com"), f"{max_label}.com")
        max_host = ".".join(["a" * 62, "b" * 62, "c" * 62, "d" * 62, "e"])
        self.assertEqual(len(max_host), 253)
        self.assertEqual(validate(max_host), max_host)

        invalid_hosts: list[Any] = [
            "",
            "   ",
            "localhost",
            "https://github.com",
            "http://ghe.example.com",
            "github.com/org",
            "github.com?x=1",
            "github.com#frag",
            "user@github.com",
            "github.com:443",
            "git hub.com",
            ".github.com",
            "github.com.",
            "github..com",
            "-github.com",
            "github-.com",
            "github.-com",
            "foo_bar.com",
            "127.0.0.1",
            "169.254.169.254",
            "10.0.0.1",
            "0.0.0.0",
            "127.1",
            "0177.0.0.1",
            "0x7f.0.0.1",
            "0x7f.0.0.0x1",
            "[::1]",
            "0.0",
            "example.123",
            f"{'a' * 64}.com",
            f"{max_host}x",
            "githüb.com",
            123,
        ]
        for bad in invalid_hosts:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate(bad)

    def test_pull_request_ref_from_input_with_enterprise_host(self) -> None:
        expected = ghark.models.PullRequestRef("owner", "repo", 12)
        self.assertEqual(
            ghark.models.PullRequestRef.from_input(
                "https://GITHUB.COM/owner/repo/pull/12"
            ),
            expected,
        )
        for value in (
            "owner/repo#12",
            "https://ghe.example.com/owner/repo/pull/12",
            "https://GHE.EXAMPLE.COM/owner/repo/pull/12/files?w=1#diff-1",
            "http://ghe.example.com/owner/repo/pull/12/commits/abc123",
            "https://ghe.example.com/owner/repo/pull/12/checks#top",
        ):
            with self.subTest(value=value):
                self.assertEqual(
                    ghark.models.PullRequestRef.from_input(
                        value, host="GHE.Example.com"
                    ),
                    expected,
                )

        with self.assertRaisesRegex(ValueError, "ghe.example.com"):
            ghark.models.PullRequestRef.from_input(
                "https://github.com/owner/repo/pull/12", host="ghe.example.com"
            )
        with self.assertRaisesRegex(ValueError, "github.com"):
            ghark.models.PullRequestRef.from_input(
                "https://ghe.example.com/owner/repo/pull/12"
            )
        with self.assertRaises(ValueError):
            ghark.models.PullRequestRef.from_input(
                "owner/repo#12", host="https://ghe.example.com"
            )

    def test_github_repository_enterprise_and_anti_spoofing(self) -> None:
        repo = ghark.discovery.github_repository
        self.assertEqual(
            repo("git@GHE.Example.com:Owner/Repo.git", host="ghe.example.com"),
            "owner/repo",
        )
        self.assertEqual(
            repo("ssh://git@ghe.example.com/owner/repo/", host="GHE.Example.com"),
            "owner/repo",
        )
        self.assertEqual(
            repo(
                "https://token@ghe.example.com/owner/re.po.git", host="ghe.example.com"
            ),
            "owner/re.po",
        )
        self.assertEqual(
            repo("ssh://git@ghe.example.com:22/owner/repo.git", host="ghe.example.com"),
            "owner/repo",
        )
        self.assertEqual(
            repo("ssh://git@github.com:443/owner/repo.git"),
            "owner/repo",
        )
        self.assertEqual(
            repo(
                "https://ghe.example.com:8443/emu_owner_1/repo.git",
                host="ghe.example.com",
            ),
            "emu_owner_1/repo",
        )
        self.assertEqual(
            repo("git@ghe.example.com:corp_team/service.git", host="ghe.example.com"),
            "corp_team/service",
        )
        self.assertIsNone(
            repo("https://github.com/owner/repo.git", host="ghe.example.com")
        )

        for spoofed in (
            "https://evil-github.com/owner/repo.git",
            "git@evil-github.com:owner/repo.git",
            "ssh://git@evil-github.com/owner/repo",
            "https://sub.github.com/owner/repo.git",
            "https://github.com.evil.com/owner/repo.git",
            "https://evil.com/git@github.com/owner/repo.git",
            "https://evil.com?x=@github.com/owner/repo.git",
            "https://evil.com#x@github.com/owner/repo.git",
            "evil?x=@github.com:owner/repo.git",
            "evil#x@github.com:owner/repo.git",
            "https://github.com:0/owner/repo.git",
            "https://github.com:bad/owner/repo.git",
        ):
            with self.subTest(spoofed=spoofed):
                self.assertIsNone(repo(spoofed))

        self.assertIsNone(
            repo("https://evil-ghe.example.com/owner/repo.git", host="ghe.example.com")
        )
        self.assertIsNone(
            repo(
                "https://ghe.example.com:0/owner/repo.git",
                host="ghe.example.com",
            )
        )
        self.assertIsNone(
            repo(
                "https://ghe.example.com:bad/owner/repo.git",
                host="ghe.example.com",
            )
        )
        with self.assertRaises(ValueError):
            repo(
                "https://ghe.example.com/owner/repo.git", host="https://ghe.example.com"
            )

    def test_git_tokens_and_gh_auth_token_for_enterprise_host(self) -> None:
        completed = subprocess.CompletedProcess(
            ["gh", "auth", "token"], 0, stdout="cli-tok\n", stderr=""
        )
        with (
            unittest.mock.patch.dict(
                os.environ,
                {"GH_ENTERPRISE_TOKEN": "ent-tok", "GH_TOKEN": "gh-tok"},
                clear=True,
            ),
        ):
            self.assertEqual(ghark.git.github_token(), "gh-tok")
            self.assertEqual(ghark.git.github_token(host="GHE.Example.com"), "ent-tok")

        with unittest.mock.patch.dict(
            os.environ,
            {
                "GH_ENTERPRISE_TOKEN": "   \t ",
                "GH_TOKEN": "  gh-tok  ",
                "GITHUB_TOKEN": "github-tok",
            },
            clear=True,
        ):
            self.assertEqual(ghark.git.github_token(host="ghe.example.com"), "gh-tok")

        with unittest.mock.patch.dict(
            os.environ,
            {"GH_TOKEN": "   ", "GITHUB_TOKEN": "github-tok"},
            clear=True,
        ):
            self.assertEqual(
                ghark.git.github_token(host="ghe.example.com"), "github-tok"
            )

        with (
            unittest.mock.patch.dict(os.environ, {}, clear=True),
            unittest.mock.patch.object(
                ghark.git.subprocess, "run", return_value=completed
            ) as run,
        ):
            self.assertEqual(ghark.git.github_token(), "cli-tok")
            self.assertEqual(run.call_args.args[0], ["gh", "auth", "token"])

            self.assertEqual(ghark.git.github_token(host="GHE.Example.com"), "cli-tok")
            self.assertEqual(
                run.call_args.args[0],
                ["gh", "auth", "token", "--hostname", "ghe.example.com"],
            )

        with (
            unittest.mock.patch.dict(
                os.environ,
                {"GHARK_HOST": "github.com", "GH_HOST": "ghe.example.com"},
                clear=True,
            ),
            unittest.mock.patch.object(
                ghark.git.subprocess, "run", return_value=completed
            ) as run,
        ):
            self.assertEqual(ghark.git.github_token(host="github.com"), "cli-tok")
            self.assertEqual(
                run.call_args.args[0],
                ["gh", "auth", "token", "--hostname", "github.com"],
            )

        failed = subprocess.CompletedProcess(
            ["gh"], 1, stdout="", stderr="not logged in"
        )
        with (
            unittest.mock.patch.dict(os.environ, {}, clear=True),
            unittest.mock.patch.object(
                ghark.git.subprocess, "run", return_value=failed
            ),
            self.assertRaisesRegex(
                RuntimeError, "GH_ENTERPRISE_TOKEN.*--hostname ghe.example.com"
            ),
        ):
            ghark.git.github_token(host="ghe.example.com")

    def test_config_ghark_host_precedence_and_validation(self) -> None:
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(ghark.config.ghark_host(), "github.com")

        with unittest.mock.patch.dict(
            os.environ, {"GH_HOST": "GHE.Example.com"}, clear=True
        ):
            self.assertEqual(ghark.config.ghark_host(), "ghe.example.com")

        with unittest.mock.patch.dict(
            os.environ,
            {
                "GHARK_HOST": "primary.example.com",
                "GH_HOST": "secondary.example.com",
                "GH_ENTERPRISE_TOKEN": "ent-tok",
            },
            clear=True,
        ):
            self.assertEqual(ghark.config.ghark_host(), "primary.example.com")
            settings = ghark.config.settings_from_env()
            self.assertEqual(settings.host, "primary.example.com")
            self.assertEqual(settings.github_token, "ent-tok")

        with unittest.mock.patch.dict(
            os.environ, {"GHARK_HOST": "   ", "GH_HOST": "ghe.example.com"}, clear=True
        ):
            self.assertEqual(ghark.config.ghark_host(), "ghe.example.com")

        for env in (
            {"GHARK_HOST": "https://ghe.example.com"},
            {"GH_HOST": "bad host"},
        ):
            with (
                self.subTest(env=env),
                unittest.mock.patch.dict(os.environ, env, clear=True),
                self.assertRaises(ValueError),
            ):
                ghark.config.ghark_host()

        self.assertEqual(
            ghark.config.Settings(github_token="tok", host="GHE.Example.com").host,
            "ghe.example.com",
        )
        with self.assertRaises(ValueError):
            ghark.config.Settings(github_token="tok", host="127.0.0.1")

    async def test_github_client_routes_default_and_enterprise_urls(self) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        watch = ghark.models.WatchState.initial(pr, _snapshot(), "c0", cursor)

        for configured_host, expected_gql, expected_rest in (
            (
                "github.com",
                "https://api.github.com/graphql",
                "https://api.github.com/repos/owner/repo/pulls/12/comments",
            ),
            (
                "GHE.Example.com",
                "https://ghe.example.com/api/graphql",
                "https://ghe.example.com/api/v3/repos/owner/repo/pulls/12/comments",
            ),
        ):
            seen_urls: list[str] = []

            def respond(
                request: httpx.Request, urls: list[str] = seen_urls
            ) -> httpx.Response:
                urls.append(str(request.url).split("?", 1)[0])
                if request.method == "POST":
                    payload = _pr_payload(
                        timeline_items={
                            "nodes": [],
                            "pageInfo": {"hasNextPage": False, "endCursor": "c1"},
                        },
                        updated_at="2026-01-01T00:05:00Z",
                    )
                    return httpx.Response(
                        200,
                        json={"data": {"repository": {"pullRequest": payload}}},
                    )
                return httpx.Response(200, json=[])

            client = ghark.gh.client.GitHubClient("test-token", host=configured_host)
            self.assertEqual(client.host, configured_host.lower())
            await client._client.aclose()
            client._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
            try:
                await client.observation(watch)
            finally:
                await client.close()

            self.assertEqual(seen_urls, [expected_gql, expected_rest])

        with self.assertRaises(ValueError):
            ghark.gh.client.GitHubClient("test-token", host="https://ghe.example.com")

    async def test_session_service_and_discovery_use_configured_enterprise_host(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp)
            _git(repo, "init", "--quiet", "--initial-branch=main")
            _git(repo, "commit", "--quiet", "--allow-empty", "-m", "init")
            _git(repo, "checkout", "--quiet", "-b", "feature-ghe")
            _git(
                repo,
                "remote",
                "add",
                "origin",
                "git@ghe.example.com:corp/service.git",
            )
            _git(
                repo,
                "remote",
                "add",
                "public",
                "https://github.com/public/service.git",
            )

            github = await _mock_client(
                _discovery_responder(
                    [
                        ("corp", "service", 7, "feature-ghe"),
                        ("public", "service", 8, "feature-ghe"),
                    ]
                )
            )
            try:
                state = ghark.session.SessionState()
                service = ghark.server.SessionService(
                    state, github, host="GHE.Example.com"
                )
                await service.discover(repo)
                self.assertEqual(
                    [str(w.pr) for w in state.subscriptions()], ["corp/service#7"]
                )

                sub = await service.dispatch(
                    "subscribe",
                    {"pr": "https://ghe.example.com/corp/other/pull/9"},
                )
                assert isinstance(sub, dict)
                self.assertEqual(sub["status"], "subscribed")
                self.assertEqual(sub["pr"], "corp/other#9")

                bad = await service.dispatch(
                    "subscribe",
                    {"pr": "https://github.com/corp/other/pull/9"},
                )
                self.assertIsInstance(bad, CallToolResult)
                assert isinstance(bad, CallToolResult)
                self.assertTrue(bad.isError)

                unsub = await service.dispatch(
                    "unsubscribe",
                    {"pr": "https://ghe.example.com/corp/other/pull/9"},
                )
                assert isinstance(unsub, dict)
                self.assertEqual(unsub["status"], "unsubscribed")

                with self.assertRaises(ValueError):
                    ghark.server.SessionService(state, github, host="127.0.0.1")
            finally:
                await github.close()

    def test_validate_github_host_rejects_local_and_localhost_domains(self) -> None:
        for bad in (
            "localhost",
            "foo.localhost",
            "a.b.LOCALHOST",
            "foo.local",
            "printer.LOCAL",
        ):
            with self.subTest(host=bad), self.assertRaises(ValueError):
                ghark.models.validate_github_host(bad)
