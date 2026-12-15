"""Behavior checks for pure projections, session state, and GitHub reads."""

import asyncio
import contextlib
import dataclasses
import datetime
import importlib.metadata
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from collections.abc import Callable, Sequence
from typing import Any, get_type_hints

import anyio
import httpx
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.server.models import InitializationOptions
from mcp.server.session import ServerSession
from mcp.shared.message import SessionMessage
from mcp.types import (
    CallToolResult,
    JSONRPCMessage,
    JSONRPCNotification,
    JSONRPCRequest,
    ListToolsRequest,
    PingRequest,
    ServerCapabilities,
)
from pydantic import ValidationError

import ghark.channel
import ghark.config
import ghark.discovery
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
import ghark.watcher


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
            created_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
        )

        event = ghark.models.ActivityEvent(
            pr, _snapshot(), comment.bounded()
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
        self.assertNotIn("created_at", payload)
        self.assertNotIn("review_state", payload)
        self.assertNotIn("failed_checks", payload)

        self.assertEqual(len(event.summary), 180)
        self.assertIn(event.summary, message.content)
        self.assertNotIn("+line 29", message.content)
        self.assertNotIn("ghark/models.py", message.content)
        self.assertNotIn(long_body, message.content)

    def test_thread_comment_rejects_bad_id_or_naive_created_at(self) -> None:
        now = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        for bad_id in (0, -1, True, False):
            with self.subTest(comment_id=bad_id), self.assertRaises(ValueError):
                ghark.models.ThreadCommentDetail(
                    comment_id=bad_id, body="note", actor="alice", created_at=now
                )
        with self.assertRaises(ValueError):
            ghark.models.ThreadCommentDetail(
                comment_id=1,
                body="note",
                actor="alice",
                created_at=datetime.datetime(2026, 1, 1),
            )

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
        base_keys = {"pr", "url", "title", "kind", "summary", "actor", "actionable"}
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
        ):
            with self.subTest(unsigned=unsigned):
                self.assertFalse(ghark.models.has_agent_signature(unsigned))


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
        first = ghark.models.ThreadCommentDetail(
            comment_id=1,
            body="Rename this.",
            actor="alice",
            created_at=cursor + datetime.timedelta(seconds=10),
        )
        second = ghark.models.ThreadCommentDetail(
            comment_id=2,
            body="And this.",
            actor="bob",
            created_at=cursor + datetime.timedelta(seconds=70),
        )

        def poll(
            seconds: int, *comments: ghark.models.ThreadCommentDetail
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
                ghark.models.ThreadCommentDetail(
                    comment_id=1,
                    body="Drafted.",
                    actor="alice",
                    review_id=50,
                    created_at=before,
                ),
                # An edit to a comment from a review submitted earlier.
                ghark.models.ThreadCommentDetail(
                    comment_id=2,
                    body="Edited.",
                    actor="alice",
                    review_id=40,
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
                    ghark.models.ThreadCommentDetail(
                        comment_id=1,
                        body="Inline comment.",
                        actor="reviewer",
                        review_id=60,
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


class GitHubProjectionTests(unittest.TestCase):
    def test_snapshot_extracts_failed_check_runs_and_status_contexts(self) -> None:
        nodes = [
            None,
            {"__typename": "FutureContext", "state": "FAILURE"},
            {
                "__typename": "CheckRun",
                "name": "unit-tests",
                "status": "COMPLETED",
                "conclusion": "FAILURE",
                "detailsUrl": "https://github.com/owner/repo/actions/runs/1",
            },
            {
                "__typename": "CheckRun",
                "name": "lint",
                "status": "COMPLETED",
                "conclusion": "TIMED_OUT",
                "detailsUrl": None,
            },
            {
                "__typename": "CheckRun",
                "name": "approval-gate",
                "status": "COMPLETED",
                "conclusion": "ACTION_REQUIRED",
                "detailsUrl": "https://example.test/gate",
            },
            {
                "__typename": "CheckRun",
                "name": "bootstrap",
                "status": "COMPLETED",
                "conclusion": "STARTUP_FAILURE",
            },
            {
                "__typename": "CheckRun",
                "name": "slow-job",
                "status": "COMPLETED",
                "conclusion": "CANCELLED",
                "detailsUrl": "https://example.test/cancelled",
            },
            {
                "__typename": "CheckRun",
                "name": "in-progress",
                "status": "IN_PROGRESS",
                "conclusion": None,
            },
            {
                "__typename": "CheckRun",
                "name": "passed",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
            },
            {
                "__typename": "CheckRun",
                "name": "neutral",
                "status": "COMPLETED",
                "conclusion": "NEUTRAL",
            },
            {
                "__typename": "CheckRun",
                "name": "skipped",
                "status": "COMPLETED",
                "conclusion": "SKIPPED",
            },
            {
                "__typename": "StatusContext",
                "context": "ci/build",
                "state": "FAILURE",
                "targetUrl": "https://ci.example.test/1",
            },
            {
                "__typename": "StatusContext",
                "context": "ci/deploy",
                "state": "ERROR",
                "targetUrl": None,
            },
            {
                "__typename": "StatusContext",
                "context": "ci/ok",
                "state": "SUCCESS",
                "targetUrl": "https://ci.example.test/ok",
            },
            {
                "__typename": "StatusContext",
                "context": "ci/pending",
                "state": "PENDING",
            },
        ]
        expected = (
            ghark.models.CheckFailure(
                "unit-tests",
                "FAILURE",
                "https://github.com/owner/repo/actions/runs/1",
            ),
            ghark.models.CheckFailure("lint", "TIMED_OUT", ""),
            ghark.models.CheckFailure(
                "approval-gate", "ACTION_REQUIRED", "https://example.test/gate"
            ),
            ghark.models.CheckFailure("bootstrap", "STARTUP_FAILURE", ""),
            ghark.models.CheckFailure(
                "slow-job", "CANCELLED", "https://example.test/cancelled"
            ),
            ghark.models.CheckFailure(
                "ci/build", "FAILURE", "https://ci.example.test/1"
            ),
            ghark.models.CheckFailure("ci/deploy", "ERROR", ""),
        )
        pr_with_checks = {
            "commits": {
                "nodes": [
                    {"commit": {"statusCheckRollup": {"contexts": {"nodes": nodes}}}}
                ]
            }
        }
        self.assertEqual(
            ghark.gh.gql_parse_failed_checks(
                {"repository": {"pullRequest": pr_with_checks}}
            ),
            expected,
        )
        self.assertEqual(ghark.gh.gql_parse_failed_checks({}), ())
        for empty_pr in (
            {},
            {"commits": None},
            {"commits": {"nodes": []}},
            {"commits": {"nodes": [None]}},
            {"commits": {"nodes": [{"commit": None}]}},
            {"commits": {"nodes": [{"commit": {"statusCheckRollup": None}}]}},
            {
                "commits": {
                    "nodes": [{"commit": {"statusCheckRollup": {"contexts": None}}}]
                }
            },
            {
                "commits": {
                    "nodes": [
                        {"commit": {"statusCheckRollup": {"contexts": {"nodes": None}}}}
                    ]
                }
            },
        ):
            with self.subTest(empty_pr=empty_pr):
                self.assertEqual(
                    ghark.gh.gql_parse_failed_checks(
                        {"repository": {"pullRequest": empty_pr}}
                    ),
                    (),
                )
        self.assertEqual(
            ghark.gh.gql_parse_failed_checks(
                {
                    "repository": {
                        "pullRequest": {
                            "commits": {
                                "nodes": [
                                    {
                                        "commit": {
                                            "statusCheckRollup": {
                                                "contexts": {
                                                    "nodes": [
                                                        {
                                                            "__typename": "CheckRun",
                                                            "name": "stale",
                                                            "conclusion": "FAILURE",
                                                        }
                                                    ]
                                                }
                                            }
                                        }
                                    },
                                    {
                                        "commit": {
                                            "statusCheckRollup": {
                                                "contexts": {
                                                    "nodes": [
                                                        {
                                                            "__typename": "CheckRun",
                                                            "name": "latest-fail",
                                                            "conclusion": "FAILURE",
                                                            "detailsUrl": "https://example.test/latest",
                                                        }
                                                    ]
                                                }
                                            }
                                        }
                                    },
                                    None,
                                ]
                            }
                        }
                    }
                }
            ),
            (
                ghark.models.CheckFailure(
                    "latest-fail", "FAILURE", "https://example.test/latest"
                ),
            ),
        )

    def test_null_safe_projections(self) -> None:
        record = _pr_payload(timeline_items={})
        record["headRefOid"] = None
        record["title"] = None
        record["url"] = None
        parsed = ghark.gh.gql_parse_pull_request(
            {"repository": {"pullRequest": record}}
        )
        assert parsed is not None
        snapshot = parsed.to_snapshot()
        self.assertEqual(snapshot.head_oid, "")
        self.assertEqual(snapshot.title, "(untitled)")
        self.assertEqual(snapshot.url, "")

        with self.assertLogs("ghark", "WARNING") as logs:
            entries = ghark.gh.gql_parse_timeline(
                [None], pr=ghark.models.PullRequestRef("owner", "repo", 12)
            )
        self.assertEqual(entries, ())
        self.assertIn("owner/repo#12", logs.output[0])

    def test_gql_has_pull_request_and_tuple_checks_nodes(self) -> None:
        self.assertTrue(
            ghark.gh.gql_has_pull_request({"repository": {"pullRequest": {}}})
        )
        self.assertTrue(
            ghark.gh.gql_has_pull_request(
                {"pr0": {"pullRequest": {"state": "OPEN"}}}, alias="pr0"
            )
        )
        for bad_data in (
            {},
            {"repository": None},
            {"repository": "not-a-dict"},
            {"repository": {}},
            {"repository": {"pullRequest": None}},
            {"repository": {"pullRequest": "not-a-dict"}},
            {"repository": {"pullRequest": 123}},
            {"repository": {"pullRequest": []}},
        ):
            with self.subTest(bad_data=bad_data):
                self.assertFalse(ghark.gh.gql_has_pull_request(bad_data))

        tuple_pr = _pr_payload(timeline_items={})
        tuple_pr["commits"] = {
            "nodes": ({"commit": {"statusCheckRollup": {"state": "FAILURE"}}},)
        }
        parsed = ghark.gh.gql_parse_pull_request(
            {"repository": {"pullRequest": tuple_pr}}
        )
        assert parsed is not None
        self.assertIs(parsed.checks, ghark.models.CheckState.FAILURE)

    def test_timeline_entry_preserves_review_state_urls_and_database_ids(self) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        snapshot = _snapshot()

        (review,) = ghark.gh.gql_parse_timeline(
            [
                {
                    "__typename": "PullRequestReview",
                    "fullDatabaseId": "99",
                    "state": "CHANGES_REQUESTED",
                    "body": "Please fix this.",
                    "url": "https://github.com/owner/repo/pull/12#pullrequestreview-99",
                    "author": {"login": "reviewer"},
                }
            ]
        )
        self.assertEqual(
            review,
            ghark.models.ReviewDetail(
                actor="reviewer",
                state=ghark.models.ReviewState.CHANGES_REQUESTED,
                body="Please fix this.",
                review_id=99,
                url="https://github.com/owner/repo/pull/12#pullrequestreview-99",
            ),
        )
        review_payload = ghark.models.ActivityEvent.from_timeline(
            pr, snapshot, review
        ).as_dict()
        self.assertEqual(review_payload["review_id"], 99)
        self.assertNotIn("comment_id", review_payload)

        (missing_state,) = ghark.gh.gql_parse_timeline(
            [{"__typename": "PullRequestReview", "state": "", "body": "Note"}]
        )
        self.assertEqual(
            missing_state,
            ghark.models.ReviewDetail(
                state=ghark.models.ReviewState.REVIEWED, body="Note"
            ),
        )

        (unknown_state,) = ghark.gh.gql_parse_timeline(
            [{"__typename": "PullRequestReview", "state": "FUTURE_STATE", "body": "Hi"}]
        )
        self.assertEqual(
            unknown_state,
            ghark.models.ReviewDetail(
                state=ghark.models.ReviewState.UNKNOWN, body="Hi"
            ),
        )

        (comment,) = ghark.gh.gql_parse_timeline(
            [
                {
                    "__typename": "IssueComment",
                    "fullDatabaseId": "55",
                    "body": "Looks good.",
                    "url": "https://github.com/owner/repo/pull/12#issuecomment-55",
                    "author": {"login": "reviewer"},
                }
            ]
        )
        self.assertEqual(
            comment,
            ghark.models.CommentDetail(
                actor="reviewer",
                body="Looks good.",
                comment_id=55,
                url="https://github.com/owner/repo/pull/12#issuecomment-55",
            ),
        )
        comment_payload = ghark.models.ActivityEvent.from_timeline(
            pr, snapshot, comment
        ).as_dict()
        self.assertEqual(comment_payload["comment_id"], 55)
        self.assertNotIn("review_id", comment_payload)

        (empty_commit,) = ghark.gh.gql_parse_timeline(
            [
                {
                    "__typename": "PullRequestCommit",
                    "commit": {"author": {"name": "Alice"}},
                }
            ]
        )
        self.assertEqual(
            empty_commit,
            ghark.models.CommitDetail(headline="", actor="Alice"),
        )
        self.assertEqual(
            ghark.models.ActivityEvent.from_timeline(
                pr, snapshot, empty_commit
            ).summary,
            "New commit",
        )

    def test_review_comment_extracts_rich_fields_and_fallbacks(self) -> None:
        long_hunk = "\n".join(f"+line {i}" for i in range(1, 30))
        record = {
            "id": 42,
            "created_at": "2026-01-01T00:00:10Z",
            "body": "Please rename.",
            "user": {"login": "reviewer"},
            "pull_request_review_id": 99,
            "path": "ghark/models.py",
            "line": None,
            "original_line": 88,
            "diff_hunk": long_hunk,
            "in_reply_to_id": 17,
            "html_url": "https://github.com/owner/repo/pull/12#discussion_r42",
        }

        (comment,) = ghark.gh.rest_parse_review_comments([record])

        self.assertEqual(comment.comment_id, 42)
        self.assertEqual(comment.review_id, 99)
        self.assertEqual(comment.path, "ghark/models.py")
        self.assertEqual(comment.line, 88)
        self.assertEqual(comment.in_reply_to_id, 17)
        self.assertEqual(
            comment.url, "https://github.com/owner/repo/pull/12#discussion_r42"
        )
        self.assertEqual(comment.diff_hunk, long_hunk)
        event = ghark.models.ActivityEvent(
            ghark.models.PullRequestRef("owner", "repo", 12),
            _snapshot(),
            comment.bounded(),
        )
        assert isinstance(event.detail, ghark.models.ThreadCommentDetail)
        self.assertEqual(
            event.detail.diff_hunk, ghark.models.bound_diff_hunk(long_hunk)
        )
        self.assertTrue(event.detail.diff_hunk.startswith("…\n"))
        self.assertTrue(event.detail.diff_hunk.endswith("+line 29"))

        # Booleans and non-integers are rejected for line and in_reply_to_id.
        bad_types = dict(
            record, line=True, original_line=False, in_reply_to_id=True, html_url=None
        )
        (sanitized,) = ghark.gh.rest_parse_review_comments([bad_types])
        self.assertIsNone(sanitized.line)
        self.assertIsNone(sanitized.in_reply_to_id)
        self.assertEqual(sanitized.url, "")


class GraphQLQueryTests(unittest.TestCase):
    def _assert_balanced_delimiters(self, query: str) -> None:
        self.assertEqual(query.count("{"), query.count("}"))
        self.assertEqual(query.count("("), query.count(")"))
        self.assertEqual(query.count("["), query.count("]"))
        self.assertGreater(query.count("{"), 0)

    def test_viewer_login_query_syntax(self) -> None:
        query = ghark.gh.gql.gql_viewer_login().render()
        self._assert_balanced_delimiters(query)
        self.assertTrue(query.startswith("query {"))
        self.assertIn("viewer {", query)
        self.assertIn("login", query)

    def test_viewer_pull_requests_query_syntax(self) -> None:
        query = ghark.gh.gql.gql_viewer_pull_requests().render()
        self._assert_balanced_delimiters(query)
        self.assertIn("query ViewerPullRequests(", query)
        self.assertIn("$after: String", query)
        self.assertIn("states: OPEN", query)
        self.assertNotIn('"OPEN"', query)
        self.assertIn("first: 100", query)
        self.assertIn("after: $after", query)
        self.assertIn("number", query)
        self.assertIn("headRefName", query)
        self.assertIn("repository {", query)
        self.assertIn("name", query)
        self.assertIn("owner {", query)
        self.assertIn("login", query)
        self.assertIn("hasNextPage", query)
        self.assertIn("endCursor", query)

    def test_baseline_query_syntax(self) -> None:
        query = ghark.gh.gql.gql_baseline().render()
        self._assert_balanced_delimiters(query)
        self.assertIn("query PullRequest(", query)
        self.assertIn("$owner: String!", query)
        self.assertIn("$name: String!", query)
        self.assertIn("$number: Int!", query)
        self.assertIn("owner: $owner", query)
        self.assertIn("name: $name", query)
        self.assertIn("number: $number", query)
        self.assertIn("...PullRequestSnapshot", query)
        self.assertIn("fragment PullRequestSnapshot on PullRequest {", query)
        for field_name in (
            "url",
            "title",
            "state",
            "merged",
            "mergeable",
            "mergeStateStatus",
            "headRefOid",
            "updatedAt",
            "statusCheckRollup",
        ):
            self.assertIn(field_name, query)
        self.assertIn("last: 1", query)
        self.assertIn("states: [PENDING]", query)
        self.assertNotIn('"PENDING"', query)
        self.assertIn("first: 10", query)
        self.assertIn("fullDatabaseId", query)

    def test_activity_query_syntax(self) -> None:
        query = ghark.gh.gql.gql_activity().render()
        self._assert_balanced_delimiters(query)
        self.assertIn("query PullRequestEvents(", query)
        self.assertIn("$owner: String!", query)
        self.assertIn("$name: String!", query)
        self.assertIn("$number: Int!", query)
        self.assertIn("$after: String", query)
        self.assertIn("...PullRequestSnapshot", query)
        self.assertIn("fragment PullRequestSnapshot on PullRequest {", query)
        self.assertIn("...TimelineItem", query)
        self.assertIn("fragment TimelineItem on PullRequestTimelineItems {", query)
        self.assertIn("first: 100", query)
        self.assertNotIn("first: 20", query)
        self.assertIn("after: $after", query)
        expected_item_types = (
            "itemTypes: [PULL_REQUEST_COMMIT, PULL_REQUEST_REVIEW, "
            "ISSUE_COMMENT, CLOSED_EVENT, REOPENED_EVENT, MERGED_EVENT, "
            "REVIEW_REQUESTED_EVENT, READY_FOR_REVIEW_EVENT, LABELED_EVENT]"
        )
        self.assertIn(expected_item_types, query)
        self.assertNotIn('"PULL_REQUEST_COMMIT"', query)
        self.assertIn("__typename", query)
        for fragment in (
            "... on PullRequestCommit {",
            "... on PullRequestReview {",
            "... on IssueComment {",
            "... on ClosedEvent {",
            "... on ReopenedEvent {",
            "... on MergedEvent {",
            "... on ReviewRequestedEvent {",
            "... on ReadyForReviewEvent {",
            "... on LabeledEvent {",
        ):
            self.assertIn(fragment, query)
        for inner_field in (
            "messageHeadline",
            "author {",
            "name",
            "fullDatabaseId",
            "state",
            "body",
            "url",
            "login",
            "actor {",
        ):
            self.assertIn(inner_field, query)
        self.assertIn("hasNextPage", query)
        self.assertIn("endCursor", query)

    def test_failed_checks_query_syntax(self) -> None:
        query = ghark.gh.gql.gql_failed_checks().render()
        self._assert_balanced_delimiters(query)
        self.assertIn("query PullRequestFailedChecks(", query)
        self.assertIn("$owner: String!", query)
        self.assertIn("$name: String!", query)
        self.assertIn("$number: Int!", query)
        self.assertIn("contexts(", query)
        self.assertIn("last: 100", query)
        self.assertIn("__typename", query)
        self.assertIn("... on CheckRun {", query)
        self.assertIn("name", query)
        self.assertIn("conclusion", query)
        self.assertIn("detailsUrl", query)
        self.assertIn("... on StatusContext {", query)
        self.assertIn("context", query)
        self.assertIn("state", query)
        self.assertIn("targetUrl", query)

    def test_batch_activity_query_syntax(self) -> None:
        now = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        watches = [
            ghark.models.WatchState.initial(
                ghark.models.PullRequestRef("org-a", "repo-a", 10),
                _snapshot(),
                "cur0",
                now,
            ),
            ghark.models.WatchState.initial(
                ghark.models.PullRequestRef("org-b", "repo-b", 20),
                _snapshot(),
                None,
                now,
            ),
        ]
        operation, variables = ghark.gh.gql.gql_batch_activity(watches)
        query = operation.render()
        self._assert_balanced_delimiters(query)
        self.assertIn("query PullRequestBatch(", query)
        for idx in (0, 1):
            self.assertIn(f"$owner{idx}: String!", query)
            self.assertIn(f"$name{idx}: String!", query)
            self.assertIn(f"$number{idx}: Int!", query)
            self.assertIn(f"$after{idx}: String", query)
            self.assertIn(f"pr{idx}: repository(", query)
            self.assertIn(f"owner: $owner{idx}", query)
            self.assertIn(f"name: $name{idx}", query)
            self.assertIn(f"number: $number{idx}", query)
            self.assertIn(f"after: $after{idx}", query)
        self.assertEqual(query.count("...PullRequestSnapshot"), 2)
        self.assertEqual(query.count("...TimelineItem"), 2)
        self.assertEqual(
            query.count("fragment PullRequestSnapshot on PullRequest {"), 1
        )
        self.assertEqual(
            query.count("fragment TimelineItem on PullRequestTimelineItems {"), 1
        )
        self.assertIn("first: 20", query)
        self.assertNotIn("first: 100", query)
        self.assertIn(
            "itemTypes: [PULL_REQUEST_COMMIT, PULL_REQUEST_REVIEW, "
            "ISSUE_COMMENT, CLOSED_EVENT, REOPENED_EVENT, MERGED_EVENT, "
            "REVIEW_REQUESTED_EVENT, READY_FOR_REVIEW_EVENT, LABELED_EVENT]",
            query,
        )
        self.assertNotIn('"PULL_REQUEST_COMMIT"', query)
        self.assertIn("... on PullRequestReview {", query)
        self.assertEqual(
            variables,
            {
                "owner0": "org-a",
                "name0": "repo-a",
                "number0": 10,
                "after0": "cur0",
                "owner1": "org-b",
                "name1": "repo-b",
                "number1": 20,
                "after1": None,
            },
        )

    def test_batch_activity_query_empty_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            ghark.gh.gql.gql_batch_activity([])

    def test_batch_activity_query_is_compact_and_fresh(self) -> None:
        now = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        watches = [
            ghark.models.WatchState.initial(
                ghark.models.PullRequestRef("org", "repo", idx + 1),
                _snapshot(),
                f"cur{idx}",
                now,
            )
            for idx in range(20)
        ]
        op_first, _ = ghark.gh.gql.gql_batch_activity(watches)
        op_second, _ = ghark.gh.gql.gql_batch_activity(watches)
        query_first = op_first.render()
        query_second = op_second.render()

        self._assert_balanced_delimiters(query_first)
        self.assertLess(len(query_first), 15_000)
        self.assertEqual(
            query_first.count("fragment PullRequestSnapshot on PullRequest {"), 1
        )
        self.assertEqual(
            query_first.count("fragment TimelineItem on PullRequestTimelineItems {"), 1
        )
        self.assertIsNot(op_first, op_second)
        self.assertEqual(query_first, query_second)

    def test_gql_and_schema_typename_parity(self) -> None:
        timeline_query = ghark.gh.gql_timeline_item().render()
        requested_timeline = frozenset(
            re.findall(r"^  \.\.\.\s+on\s+(\w+)", timeline_query, re.MULTILINE)
        )
        spec_timeline = frozenset(
            frag.type for _, frag in ghark.gh.gql_timeline_specs()
        )
        self.assertEqual(requested_timeline, spec_timeline)
        self.assertEqual(requested_timeline, ghark.gh.TIMELINE_TYPENAMES)
        self.assertIn("... on User {", timeline_query)
        self.assertIn("... on Team {", timeline_query)
        self.assertIn("... on Bot {", timeline_query)
        self.assertIn("... on Mannequin {", timeline_query)

        checks_query = ghark.gh.gql_failed_checks().render()
        requested_checks = frozenset(re.findall(r"\.\.\.\s+on\s+(\w+)", checks_query))
        self.assertEqual(requested_checks, ghark.gh.CHECK_CONTEXT_TYPENAMES)

    def test_git_and_config_import_isolation(self) -> None:
        checks = (
            (
                "ghark.git",
                "{'httpx', 'pydantic', 'graphql_query', 'mcp', 'typer', "
                "'ghark.cli', 'ghark.gh', 'ghark.gh.client', 'ghark.gh.schema', "
                "'ghark.gh.gql'}",
            ),
            (
                "ghark.config",
                "{'httpx', 'pydantic', 'graphql_query', 'mcp', 'typer', "
                "'ghark.cli', 'ghark.gh', 'ghark.gh.client', 'ghark.gh.schema', "
                "'ghark.gh.gql'}",
            ),
        )
        for module, forbidden in checks:
            with self.subTest(module=module):
                script = (
                    f"import sys, {module}; "
                    f"forbidden = {forbidden}; "
                    "loaded = sorted(forbidden.intersection(sys.modules)); "
                    "assert not loaded, loaded"
                )
                subprocess.run([sys.executable, "-c", script], check=True, timeout=30)

    def test_schema_fault_isolation_and_edge_cases(self) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)

        # Malformed, null, and unknown timeline nodes are skipped individually.
        with self.assertLogs("ghark", "WARNING") as logs:
            timeline = ghark.gh.gql_parse_timeline(
                [
                    None,
                    123,
                    {"__typename": "FutureEvent", "actor": {"login": "x"}},
                    {
                        "__typename": "PullRequestReview",
                        "state": "PENDING",
                        "body": "draft",
                    },
                    {
                        "__typename": "PullRequestReview",
                        "fullDatabaseId": "5697166279",
                        "state": "   ",
                        "body": "blank state",
                        "author": None,
                    },
                    {
                        "__typename": "IssueComment",
                        "fullDatabaseId": "not-a-number",
                        "body": "hi",
                        "author": {"login": "alice"},
                    },
                    {
                        "__typename": "IssueComment",
                        "fullDatabaseId": True,
                        "body": "bool id",
                    },
                    {
                        "__typename": "IssueComment",
                        "fullDatabaseId": 77,
                        "body": "int id",
                    },
                ],
                pr=pr,
            )
        self.assertEqual(len(logs.output), 3)
        self.assertTrue(any("FutureEvent" in line for line in logs.output))
        self.assertEqual(
            timeline,
            (
                ghark.models.ReviewDetail(
                    actor="",
                    state=ghark.models.ReviewState.REVIEWED,
                    body="blank state",
                    review_id=5697166279,
                ),
                ghark.models.CommentDetail(
                    actor="alice",
                    body="hi",
                    comment_id=None,
                ),
                ghark.models.CommentDetail(
                    actor="",
                    body="bool id",
                    comment_id=None,
                ),
                ghark.models.CommentDetail(
                    actor="",
                    body="int id",
                    comment_id=77,
                ),
            ),
        )

        # Pending review alone logs no warning.
        with self.assertNoLogs("ghark", "WARNING"):
            self.assertEqual(
                ghark.gh.gql_parse_timeline(
                    [{"__typename": "PullRequestReview", "state": "PENDING"}]
                ),
                (),
            )

        # Blank title and unknown enum values degrade cleanly.
        pr_payload = ghark.gh.gql_parse_pull_request(
            {
                "repository": {
                    "pullRequest": {
                        "title": "   ",
                        "state": "FUTURE_STATE",
                        "mergeable": 42,
                        "mergeStateStatus": "FUTURE_MERGE",
                        "commits": {
                            "nodes": [
                                {
                                    "commit": {
                                        "statusCheckRollup": {"state": "FUTURE_CHECK"}
                                    }
                                }
                            ]
                        },
                    }
                }
            }
        )
        assert pr_payload is not None
        snap = pr_payload.to_snapshot()
        self.assertEqual(snap.title, "(untitled)")
        self.assertIs(snap.status, ghark.models.PullRequestStatus.UNKNOWN)
        self.assertIs(snap.mergeable, ghark.models.Mergeability.UNKNOWN)
        self.assertIs(snap.merge_state, ghark.models.MergeState.UNKNOWN)
        self.assertIs(snap.checks, ghark.models.CheckState.UNKNOWN)

        # Direct Python-field validation preserves explicit flattened fields.
        direct = ghark.gh.schema.PullRequestPayload.model_validate(
            {
                "checks": "SUCCESS",
                "timeline_nodes": ({"__typename": "PullRequestCommit"},),
                "timeline_page": {"hasNextPage": True, "endCursor": "c1"},
                "pending_review_ids": {42},
            }
        )
        self.assertIs(direct.checks, ghark.models.CheckState.SUCCESS)
        self.assertEqual(direct.timeline_nodes, ({"__typename": "PullRequestCommit"},))
        self.assertTrue(direct.timeline_page.has_next_page)
        self.assertEqual(direct.timeline_page.end_cursor, "c1")
        self.assertEqual(direct.pending_review_ids, frozenset({42}))

        # Malformed REST review comments are logged and skipped individually.
        valid_comment = {
            "id": 10,
            "created_at": "2026-01-01T02:00:00+02:00",
            "body": "ok",
            "user": {"login": "bob"},
            "line": 0,
            "original_line": 99,
        }
        with self.assertLogs("ghark", "WARNING") as comment_logs:
            comments = ghark.gh.rest_parse_review_comments(
                [
                    None,
                    {"id": 0, "created_at": "2026-01-01T00:00:00Z"},
                    {"id": True, "created_at": "2026-01-01T00:00:00Z"},
                    {"id": 5, "created_at": "2026-01-01T00:00:00"},
                    {"id": 6, "created_at": 1700000000},
                    valid_comment,
                ],
                pr=pr,
            )
        self.assertEqual(len(comment_logs.output), 5)
        self.assertEqual(len(comments), 1)
        self.assertEqual(comments[0].comment_id, 10)
        self.assertEqual(comments[0].line, 0)
        self.assertEqual(
            comments[0].created_at,
            datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC),
        )

        # Authored PRs tolerate None and skip malformed entries with a warning.
        with self.assertLogs("ghark", "WARNING") as authored_logs:
            page = ghark.gh.gql_parse_viewer_pull_requests(
                {
                    "viewer": {
                        "pullRequests": {
                            "nodes": [
                                None,
                                {"number": 0, "headRefName": "bad"},
                                {
                                    "number": 7,
                                    "headRefName": "feat",
                                    "repository": {
                                        "name": "repo",
                                        "owner": {"login": "org"},
                                    },
                                },
                            ],
                            "pageInfo": {"hasNextPage": True, "endCursor": ""},
                        }
                    }
                }
            )
        self.assertEqual(len(authored_logs.output), 1)
        self.assertEqual(
            page.pull_requests,
            (
                ghark.models.AuthoredPullRequest(
                    ghark.models.PullRequestRef("org", "repo", 7), "feat"
                ),
            ),
        )
        self.assertEqual(
            page.page_info,
            ghark.gh.PageInfo(has_next_page=True, end_cursor=None),
        )
        self.assertIs(ghark.gh.client.GitHubError, ghark.gh.GitHubError)
        self.assertIs(ghark.gh.client.GitHubClient, ghark.gh.GitHubClient)

    def test_package_version_and_user_agent(self) -> None:
        self.assertEqual(ghark.config.package_version(), ghark.server.__version__)
        client = ghark.gh.client.GitHubClient("token")
        try:
            self.assertEqual(
                client._client.headers["User-Agent"],
                f"ghark/{ghark.config.package_version()}",
            )
        finally:
            anyio.run(client.close)

        with unittest.mock.patch.object(
            importlib.metadata,
            "version",
            side_effect=importlib.metadata.PackageNotFoundError("ghark"),
        ):
            self.assertEqual(ghark.config.package_version(), "0.0.0")
            fallback_client = ghark.gh.client.GitHubClient("token")
            try:
                self.assertEqual(
                    fallback_client._client.headers["User-Agent"], "ghark/0.0.0"
                )
            finally:
                anyio.run(fallback_client.close)

    def test_gh_package_import_isolation_and_public_exports(self) -> None:
        script = (
            "import sys, ghark.gh; "
            "forbidden = {'ghark.config', 'ghark.git', 'ghark.wake', 'ghark.store'}; "
            "loaded = sorted(forbidden.intersection(sys.modules)); "
            "assert not loaded, loaded"
        )
        subprocess.run([sys.executable, "-c", script], check=True, timeout=30)
        self.assertNotIn("tolerant_enum", ghark.gh.schema.__all__)
        self.assertNotIn("ViewerPullRequestsPage", ghark.gh.schema.__all__)
        self.assertNotIn("format_validation_error", ghark.store.__all__)


class GitHubClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_baseline_and_observation_over_mock_http(self) -> None:
        calls: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            if request.url.path == "/graphql":
                query = request.read().decode()
                if "PullRequestEvents" in query:
                    pr_record = _pr_payload(
                        timeline_items={
                            "nodes": [
                                {
                                    "__typename": "PullRequestReview",
                                    "state": "APPROVED",
                                    "author": {"login": "reviewer"},
                                }
                            ],
                            "pageInfo": {
                                "hasNextPage": False,
                                "endCursor": "cursor-2",
                            },
                        }
                    )
                else:
                    pr_record = _pr_payload(
                        timeline_items={"pageInfo": {"endCursor": "cursor-1"}}
                    )
                return httpx.Response(
                    200,
                    json={"data": {"repository": {"pullRequest": pr_record}}},
                )
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 7,
                        "created_at": "2026-01-01T00:00:10Z",
                        "body": "Please update this line.",
                        "user": {"login": "reviewer"},
                    }
                ],
            )

        client = await _mock_client(respond)
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        try:
            baseline = await client.baseline(pr)
            watch = ghark.models.WatchState(
                pr=pr,
                snapshot=baseline.snapshot,
                cursors=ghark.models.WatchCursors(
                    timeline=baseline.cursors.timeline,
                    review=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
                    subscribed_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
                ),
            )
            result = await client.observation(watch)
        finally:
            await client.close()

        self.assertEqual(baseline.cursors.timeline, "cursor-1")
        self.assertEqual(result.timeline_cursor, "cursor-2")
        self.assertEqual(
            result.timeline_entries[0].kind, ghark.models.ActivityKind.REVIEW
        )
        self.assertEqual(result.review_comments[0].comment_id, 7)
        next_watch, _ = watch.apply_poll(result, frozenset())
        self.assertEqual(next_watch.cursors.seen_comment_ids, frozenset({7}))
        self.assertEqual(
            [request.url.path for request in calls],
            [
                "/graphql",
                "/graphql",
                "/repos/owner/repo/pulls/12/comments",
            ],
        )

    async def test_cursors_use_github_date_header_and_never_move_backward(self) -> None:
        dates = iter(
            [
                "Thu, 01 Jan 2026 00:00:10 GMT",
                "Thu, 01 Jan 2026 02:01:00 +0200",
                "Thu, 01 Jan 2026 00:00:30 GMT",
            ]
        )

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/graphql":
                query = request.read().decode()
                if "PullRequestEvents" in query:
                    pr_record = _pr_payload(
                        timeline_items={
                            "nodes": [],
                            "pageInfo": {"hasNextPage": False, "endCursor": "c2"},
                        }
                    )
                else:
                    pr_record = _pr_payload(
                        timeline_items={"pageInfo": {"endCursor": "c1"}}
                    )
                return httpx.Response(
                    200,
                    headers={"Date": next(dates)},
                    json={"data": {"repository": {"pullRequest": pr_record}}},
                )
            return httpx.Response(200, json=[])

        client = await _mock_client(respond)
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        try:
            baseline = await client.baseline(pr)
            watch = baseline
            first = await client.observation(watch)
            watch, _ = watch.apply_poll(first, frozenset())
            second = await client.observation(watch)
        finally:
            await client.close()

        self.assertEqual(
            baseline.cursors.review,
            datetime.datetime(2026, 1, 1, 0, 0, 10, tzinfo=datetime.UTC),
        )
        self.assertEqual(
            first.review_cursor,
            datetime.datetime(2026, 1, 1, 0, 1, 0, tzinfo=datetime.UTC),
        )
        # An earlier server Date header must not move review_cursor backward.
        self.assertEqual(second.review_cursor, first.review_cursor)
        next_watch, _ = watch.apply_poll(second, frozenset())
        self.assertEqual(next_watch.cursors.review, first.review_cursor)

    async def test_missing_or_invalid_date_header_falls_back_to_local_utc(self) -> None:
        for headers in ({}, {"Date": "not-a-date"}):
            with self.subTest(headers=headers):

                def respond(
                    request: httpx.Request,
                    response_headers: dict[str, str] = headers,
                ) -> httpx.Response:
                    pr_record = _pr_payload(
                        timeline_items={"pageInfo": {"endCursor": "c1"}}
                    )
                    return httpx.Response(
                        200,
                        headers=response_headers,
                        json={"data": {"repository": {"pullRequest": pr_record}}},
                    )

                before = datetime.datetime.now(datetime.UTC)
                client = await _mock_client(respond)
                try:
                    baseline = await client.baseline(
                        ghark.models.PullRequestRef("owner", "repo", 12)
                    )
                finally:
                    await client.close()
                after = datetime.datetime.now(datetime.UTC)

                self.assertEqual(baseline.cursors.review.tzinfo, datetime.UTC)
                self.assertGreaterEqual(baseline.cursors.review, before)
                self.assertLessEqual(baseline.cursors.review, after)

    def test_github_token_handles_missing_or_timed_out_gh(self) -> None:
        env = {
            k: v for k, v in os.environ.items() if k not in {"GH_TOKEN", "GITHUB_TOKEN"}
        }
        for error in (
            FileNotFoundError("gh"),
            subprocess.TimeoutExpired(["gh", "auth", "token"], 10),
        ):
            with (
                self.subTest(error=type(error).__name__),
                unittest.mock.patch.dict(os.environ, env, clear=True),
                unittest.mock.patch.object(
                    ghark.git.subprocess, "run", side_effect=error
                ) as run,
            ):
                with self.assertRaises(RuntimeError):
                    ghark.git.github_token()
                self.assertEqual(run.call_args.kwargs["timeout"], 10)
                self.assertIs(run.call_args.kwargs["stdin"], subprocess.DEVNULL)

    async def test_failed_checks_fetched_on_demand_and_degrade_gracefully(self) -> None:
        queries: list[str] = []
        poll_state: dict[str, Any] = {
            "checks": "SUCCESS",
            "head_oid": "commit-a",
            "contexts_error": None,
        }

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path != "/graphql":
                return httpx.Response(200, json=[])
            query = json.loads(request.read())["query"]
            if "PullRequestFailedChecks" in query:
                queries.append("PullRequestFailedChecks")
                error = poll_state["contexts_error"]
                if error == "timeout":
                    raise httpx.ConnectTimeout("timed out")
                if isinstance(error, int):
                    return httpx.Response(error)
                check_run = {
                    "__typename": "CheckRun",
                    "name": "pytest",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://example.test/1",
                }
                rollup = {"contexts": {"nodes": [check_run]}}
                pr_data = {
                    "commits": {"nodes": [{"commit": {"statusCheckRollup": rollup}}]}
                }
                return httpx.Response(
                    200,
                    json={"data": {"repository": {"pullRequest": pr_data}}},
                )
            if "PullRequestEvents" in query:
                queries.append("PullRequestEvents")
                pr_record = _pr_payload(
                    timeline_items={
                        "nodes": [],
                        "pageInfo": {"hasNextPage": False, "endCursor": "c2"},
                    }
                )
            else:
                queries.append("PullRequest")
                pr_record = _pr_payload(
                    timeline_items={"pageInfo": {"endCursor": "c1"}}
                )
            pr_record["headRefOid"] = poll_state["head_oid"]
            pr_record["commits"] = {
                "nodes": [
                    {"commit": {"statusCheckRollup": {"state": poll_state["checks"]}}}
                ]
            }
            return httpx.Response(
                200, json={"data": {"repository": {"pullRequest": pr_record}}}
            )

        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        client = await _mock_client(respond)
        try:
            watch = await client.baseline(pr)
            self.assertEqual(queries, ["PullRequest"])

            # SUCCESS poll does NOT query failed checks.
            ok_result = await client.observation(watch)
            self.assertEqual(ok_result.failed_checks, ())
            self.assertEqual(queries, ["PullRequest", "PullRequestEvents"])
            watch, _ = watch.apply_poll(ok_result, frozenset())

            # Transition to FAILURE DOES query failed checks.
            poll_state["checks"] = "FAILURE"
            fail_result = await client.observation(watch)
            self.assertEqual(
                fail_result.failed_checks,
                (
                    ghark.models.CheckFailure(
                        "pytest", "FAILURE", "https://example.test/1"
                    ),
                ),
            )
            self.assertEqual(
                queries[-2:], ["PullRequestEvents", "PullRequestFailedChecks"]
            )
            watch, _ = watch.apply_poll(fail_result, frozenset())

            # Repeated FAILURE on the same head_oid does NOT re-query failed checks.
            before_count = queries.count("PullRequestFailedChecks")
            repeat_result = await client.observation(watch)
            self.assertEqual(repeat_result.failed_checks, ())
            self.assertEqual(queries.count("PullRequestFailedChecks"), before_count)
            watch, _ = watch.apply_poll(repeat_result, frozenset())

            # Transient 502 and TransportError on a new head_oid re-raise so the
            # watch does not advance and lock empty failed_checks.
            poll_state["head_oid"] = "commit-b"
            for transient_err in (502, "timeout"):
                poll_state["contexts_error"] = transient_err
                with self.assertRaises(ghark.gh.GitHubError) as ctx:
                    await client.observation(watch)
                self.assertTrue(ctx.exception.transient)
            self.assertEqual(watch.snapshot.head_oid, "commit-a")

            # Non-transient 403/404 permissions/not-found errors degrade gracefully.
            for status_code, head_oid in ((403, "commit-b"), (404, "commit-c")):
                poll_state["head_oid"] = head_oid
                poll_state["contexts_error"] = status_code
                with self.assertLogs("ghark", "WARNING") as logs:
                    degraded = await client.observation(watch)
                self.assertEqual(degraded.failed_checks, ())
                self.assertIn("owner/repo#12", logs.output[0])
                watch, _ = watch.apply_poll(degraded, frozenset())
        finally:
            await client.close()

    async def test_failed_checks_transient_error_retries_without_locking_wake(
        self,
    ) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        attempts = 0

        def respond(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            if request.url.path != "/graphql":
                return httpx.Response(200, json=[])
            query = json.loads(request.read())["query"]
            if "PullRequestFailedChecks" in query:
                attempts += 1
                if attempts == 1:
                    return httpx.Response(502)
                check_run = {
                    "__typename": "CheckRun",
                    "name": "pytest",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://example.test/runs/9",
                }
                rollup = {"contexts": {"nodes": [check_run]}}
                pr_data = {
                    "commits": {"nodes": [{"commit": {"statusCheckRollup": rollup}}]}
                }
                return httpx.Response(
                    200, json={"data": {"repository": {"pullRequest": pr_data}}}
                )
            pr_record = _pr_payload(
                timeline_items={
                    "nodes": [],
                    "pageInfo": {"hasNextPage": False, "endCursor": "c1"},
                },
                updated_at="2026-01-01T00:00:00Z",
            )
            pr_record["headRefOid"] = "sha-broken"
            pr_record["commits"] = {
                "nodes": [{"commit": {"statusCheckRollup": {"state": "FAILURE"}}}]
            }
            return httpx.Response(
                200,
                headers={"Date": "Thu, 01 Jan 2026 00:05:00 GMT"},
                json={"data": {"repository": {"pullRequest": pr_record}}},
            )

        state = ghark.session.SessionState(reviewers=frozenset({"reviewer"}))
        state.subscribe(
            ghark.models.WatchState.initial(
                pr,
                dataclasses.replace(
                    _snapshot(),
                    head_oid="sha-ok",
                    checks=ghark.models.CheckState.SUCCESS,
                ),
                "c0",
                cursor,
                updated_at="2026-01-01T00:00:00Z",
            )
        )
        client = await _mock_client(respond)
        try:
            poller = ghark.watcher.PullRequestPoller(
                github=client,
                state=state,
                channel=ghark.channel.ClaudeChannel(),
                claude_session=None,
                interval=30,
                batch_window=0,
            )
            with self.assertLogs("ghark", "ERROR"):
                await poller.poll()
            watch_after_502 = state.watch(pr)
            assert watch_after_502 is not None
            self.assertEqual(watch_after_502.woken_ci_failure_oid, "")
            self.assertIs(
                watch_after_502.snapshot.checks, ghark.models.CheckState.SUCCESS
            )
            self.assertEqual(state.pending_count(), 0)

            await poller.poll()
        finally:
            await client.close()

        watch_after_retry = state.watch(pr)
        assert watch_after_retry is not None
        self.assertEqual(watch_after_retry.woken_ci_failure_oid, "sha-broken")
        pending = state.flush_pending()
        checks_events = [
            e.detail
            for e in pending.events
            if isinstance(e.detail, ghark.models.ChecksDetail)
        ]
        self.assertEqual(len(checks_events), 1)
        self.assertEqual(
            checks_events[0].failed_checks,
            (
                ghark.models.CheckFailure(
                    "pytest", "FAILURE", "https://example.test/runs/9"
                ),
            ),
        )

    async def test_null_reviews_and_missing_graphql_data_are_handled(self) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        pr_record = _pr_payload(timeline_items={"pageInfo": {"endCursor": "c1"}})
        pr_record["reviews"] = {
            "nodes": [
                None,
                {"fullDatabaseId": None},
                {"fullDatabaseId": "0"},
                {"fullDatabaseId": "-5"},
                {"fullDatabaseId": 0},
                {"fullDatabaseId": -5},
                {"fullDatabaseId": "42"},
            ]
        }

        client = await _mock_client(
            lambda _: httpx.Response(
                200, json={"data": {"repository": {"pullRequest": pr_record}}}
            )
        )
        try:
            baseline = await client.baseline(pr)
        finally:
            await client.close()
        self.assertEqual(baseline.cursors.pending_review_ids, frozenset({42}))

        for payload in ({}, {"data": None}):
            with self.subTest(payload=payload):
                bad_client = await _mock_client(
                    lambda _, body=payload: httpx.Response(200, json=body)
                )
                try:
                    with self.assertRaises(ghark.gh.GitHubError):
                        await bad_client.baseline(pr)
                finally:
                    await bad_client.close()

    async def test_idle_poll_skips_rest_when_updated_at_is_unchanged(self) -> None:
        rest_calls: list[httpx.Request] = []
        pr_state = {
            "updated_at": "2026-01-01T00:00:00Z",
            "date": "Thu, 01 Jan 2026 00:00:10 GMT",
            "nodes": [],
        }

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/graphql":
                query = request.read().decode()
                if "PullRequestEvents" in query:
                    pr_record = _pr_payload(
                        timeline_items={
                            "nodes": pr_state["nodes"],
                            "pageInfo": {"hasNextPage": False, "endCursor": "c1"},
                        },
                        updated_at=str(pr_state["updated_at"]),
                    )
                else:
                    pr_record = _pr_payload(
                        timeline_items={"pageInfo": {"endCursor": "c1"}},
                        updated_at=str(pr_state["updated_at"]),
                    )
                    pr_record["reviews"] = {"nodes": [{"fullDatabaseId": "50"}]}
                return httpx.Response(
                    200,
                    headers={"Date": str(pr_state["date"])},
                    json={"data": {"repository": {"pullRequest": pr_record}}},
                )
            rest_calls.append(request)
            return httpx.Response(200, headers={"ETag": '"e1"'}, json=[])

        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        client = await _mock_client(respond)
        try:
            watch = await client.baseline(pr)
            self.assertEqual(watch.cursors.pending_review_ids, frozenset({50}))

            # Unchanged updatedAt >= 1s older than server_now skips REST even when
            # pending_review_ids is non-empty.
            idle_result = await client.observation(watch)
            self.assertEqual(rest_calls, [])
            self.assertEqual(idle_result.review_comments, ())
            self.assertEqual(idle_result.review_cursor, watch.cursors.review)
            self.assertEqual(idle_result.updated_at, "2026-01-01T00:00:00Z")

            # Same-second updatedAt == server_now does NOT skip REST (1s granularity).
            pr_state["date"] = "Thu, 01 Jan 2026 00:00:00 GMT"
            same_second = await client.observation(watch)
            self.assertEqual(len(rest_calls), 1)
            self.assertEqual(same_second.review_cursor, watch.cursors.review)

            # Once server_now is >= 1s after updatedAt again, REST is skipped.
            pr_state["date"] = "Thu, 01 Jan 2026 00:00:01 GMT"
            await client.observation(watch)
            self.assertEqual(len(rest_calls), 1)

            # Timeline entries still trigger REST even if updatedAt did not advance.
            pr_state["date"] = "Thu, 01 Jan 2026 00:00:10 GMT"
            pr_state["nodes"] = [
                {
                    "__typename": "IssueComment",
                    "fullDatabaseId": "101",
                    "body": "Hi",
                    "url": "https://github.com/owner/repo/pull/12#issuecomment-101",
                    "author": {"login": "reviewer"},
                }
            ]
            active_result = await client.observation(watch)
            self.assertEqual(len(rest_calls), 2)
            assert isinstance(
                active_result.timeline_entries[0], ghark.models.CommentDetail
            )
            self.assertEqual(active_result.timeline_entries[0].comment_id, 101)
            self.assertEqual(rest_calls[1].headers.get("If-None-Match"), '"e1"')
        finally:
            await client.close()

    async def test_conditional_rest_etag_and_304_handling(self) -> None:
        rest_requests: list[httpx.Request] = []
        poll_steps = iter(
            [
                ("2026-01-01T00:01:00Z", "Thu, 01 Jan 2026 00:01:00 GMT"),
                ("2026-01-01T00:02:00Z", "Thu, 01 Jan 2026 00:02:00 GMT"),
                ("2026-01-01T00:03:00Z", "Thu, 01 Jan 2026 00:03:00 GMT"),
                ("2026-01-01T00:04:00Z", "Thu, 01 Jan 2026 00:04:00 GMT"),
                ("2026-01-01T00:05:00Z", "Thu, 01 Jan 2026 00:05:00 GMT"),
            ]
        )
        rest_responses = iter(
            [
                httpx.Response(200, headers={"ETag": '"e1"'}, json=[]),
                httpx.Response(304, headers={"ETag": '"e1-refreshed"'}),
                httpx.Response(304),
                httpx.Response(
                    200,
                    headers={"ETag": '"e2"'},
                    json=[
                        {
                            "id": 77,
                            "created_at": "2026-01-01T00:02:30Z",
                            "body": "Please rename.",
                            "user": {"login": "reviewer"},
                        }
                    ],
                ),
                httpx.Response(200, json=[]),
            ]
        )

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/graphql":
                query = request.read().decode()
                if "PullRequestEvents" not in query:
                    return httpx.Response(
                        200,
                        headers={"Date": "Thu, 01 Jan 2026 00:00:10 GMT"},
                        json={
                            "data": {
                                "repository": {
                                    "pullRequest": _pr_payload(
                                        timeline_items={
                                            "pageInfo": {"endCursor": "c0"}
                                        },
                                        updated_at="2026-01-01T00:00:00Z",
                                    )
                                }
                            }
                        },
                    )
                updated_at, date_header = next(poll_steps)
                return httpx.Response(
                    200,
                    headers={"Date": date_header},
                    json={
                        "data": {
                            "repository": {
                                "pullRequest": _pr_payload(
                                    timeline_items={
                                        "nodes": [],
                                        "pageInfo": {
                                            "hasNextPage": False,
                                            "endCursor": "c1",
                                        },
                                    },
                                    updated_at=updated_at,
                                )
                            }
                        }
                    },
                )
            rest_requests.append(request)
            return next(rest_responses)

        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        client = await _mock_client(respond)
        try:
            watch = await client.baseline(pr)
            t0 = datetime.datetime(2026, 1, 1, 0, 0, 10, tzinfo=datetime.UTC)
            self.assertEqual(watch.cursors.review, t0)

            # Poll 1: 200 [] with ETag "e1" keeps review_cursor and caches "e1".
            poll1 = await client.observation(watch)
            self.assertEqual(poll1.review_comments, ())
            self.assertEqual(poll1.review_cursor, t0)
            self.assertNotIn("If-None-Match", rest_requests[0].headers)
            self.assertEqual(
                rest_requests[0].url.params["since"], "2026-01-01T00:00:09Z"
            )
            watch, _ = watch.apply_poll(poll1, frozenset())

            # Poll 2: sends "e1", receives 304 with refreshed ETag "e1-refreshed".
            poll2 = await client.observation(watch)
            self.assertEqual(poll2.review_comments, ())
            self.assertEqual(poll2.review_cursor, t0)
            self.assertEqual(rest_requests[1].headers.get("If-None-Match"), '"e1"')
            self.assertEqual(
                rest_requests[1].url.params["since"], "2026-01-01T00:00:09Z"
            )
            watch, _ = watch.apply_poll(poll2, frozenset())

            # Poll 3: sends refreshed ETag "e1-refreshed", receives bare 304.
            poll3 = await client.observation(watch)
            self.assertEqual(poll3.review_comments, ())
            self.assertEqual(poll3.review_cursor, t0)
            self.assertEqual(
                rest_requests[2].headers.get("If-None-Match"), '"e1-refreshed"'
            )
            watch, _ = watch.apply_poll(poll3, frozenset())

            # Poll 4: sends "e1-refreshed", receives 200 [comment] -> advances cursor
            # and evicts cached ETags for this PR.
            poll4 = await client.observation(watch)
            t4 = datetime.datetime(2026, 1, 1, 0, 4, 0, tzinfo=datetime.UTC)
            self.assertEqual([c.comment_id for c in poll4.review_comments], [77])
            self.assertEqual(poll4.review_cursor, t4)
            self.assertEqual(
                rest_requests[3].headers.get("If-None-Match"), '"e1-refreshed"'
            )
            self.assertEqual(client._comment_etags, {})
            watch, _ = watch.apply_poll(poll4, frozenset())

            # Poll 5: 200 [] without ETag advances review_cursor without If-None-Match.
            poll5 = await client.observation(watch)
            t5 = datetime.datetime(2026, 1, 1, 0, 5, 0, tzinfo=datetime.UTC)
            self.assertEqual(poll5.review_comments, ())
            self.assertEqual(poll5.review_cursor, t5)
            self.assertNotIn("If-None-Match", rest_requests[4].headers)
            self.assertEqual(
                rest_requests[4].url.params["since"], "2026-01-01T00:03:59Z"
            )

            # Bounded ETag cache evicts oldest entries beyond _MAX_ETAG_CACHE.
            with unittest.mock.patch.object(ghark.gh.client, "_MAX_ETAG_CACHE", 2):
                p1 = ghark.models.PullRequestRef("owner", "repo", 1)
                p2 = ghark.models.PullRequestRef("owner", "repo", 2)
                p3 = ghark.models.PullRequestRef("owner", "repo", 3)
                client._cache_comment_etag((p1, "t"), '"1"')
                client._cache_comment_etag((p2, "t"), '"2"')
                client._cache_comment_etag((p3, "t"), '"3"')
                self.assertEqual(list(client._comment_etags), [(p2, "t"), (p3, "t")])
        finally:
            await client.close()

    async def test_malformed_rest_review_comments_are_logged_and_skipped(self) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/graphql":
                pr_record = _pr_payload(
                    timeline_items={
                        "nodes": [],
                        "pageInfo": {"hasNextPage": False, "endCursor": "c1"},
                    },
                    updated_at="2026-01-01T00:01:00Z",
                )
                return httpx.Response(
                    200,
                    headers={"Date": "Thu, 01 Jan 2026 00:01:00 GMT"},
                    json={"data": {"repository": {"pullRequest": pr_record}}},
                )
            return httpx.Response(
                200,
                json=[
                    "not-a-dict",
                    {"created_at": "2026-01-01T00:00:10Z", "body": "missing id"},
                    {"id": True, "created_at": "2026-01-01T00:00:10Z", "body": "bool"},
                    {"id": 10, "created_at": "not-a-date", "body": "bad time"},
                    {"id": 11, "created_at": None, "body": "null time"},
                    {
                        "id": 77,
                        "created_at": "2026-01-01T00:00:20Z",
                        "body": "Valid comment.",
                        "user": {"login": "reviewer"},
                    },
                ],
            )

        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        watch = ghark.models.WatchState.initial(
            pr,
            _snapshot(),
            "c0",
            datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
            updated_at="2026-01-01T00:00:00Z",
        )
        client = await _mock_client(respond)
        try:
            with self.assertLogs("ghark", "WARNING") as logs:
                result = await client.observation(watch)
        finally:
            await client.close()

        self.assertEqual([c.comment_id for c in result.review_comments], [77])
        self.assertEqual(result.review_comments[0].body, "Valid comment.")
        self.assertEqual(len(logs.output), 5)
        for line in logs.output:
            self.assertIn("owner/repo#12", line)

    async def test_observations_batches_idle_prs_into_one_graphql_and_zero_rest(
        self,
    ) -> None:
        calls: list[httpx.Request] = []
        updated_at = "2026-01-01T00:00:00Z"

        def respond(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            body = json.loads(request.read())
            self.assertEqual(request.url.path, "/graphql")
            if "PullRequestBatch" in body["query"]:
                data = {}
                for i in range(3):
                    number = body["variables"][f"number{i}"]
                    data[f"pr{i}"] = {
                        "pullRequest": _pr_payload(
                            timeline_items={
                                "nodes": [],
                                "pageInfo": {
                                    "hasNextPage": False,
                                    "endCursor": f"c{number}",
                                },
                            },
                            updated_at=updated_at,
                        )
                    }
                return httpx.Response(
                    200,
                    headers={"Date": "Thu, 01 Jan 2026 00:05:00 GMT"},
                    json={"data": data},
                )
            return httpx.Response(500)

        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        prs = [ghark.models.PullRequestRef("owner", "repo", n) for n in (1, 2, 3)]
        watches = [
            ghark.models.WatchState.initial(
                pr, _snapshot(), f"c{pr.number}", cursor, updated_at=updated_at
            )
            for pr in prs
        ]

        client = await _mock_client(respond)
        try:
            self.assertEqual(await client.observations([]), {})
            self.assertEqual(calls, [])

            results = await client.observations(watches)
            single_err = await client.observations([watches[0]])
        finally:
            await client.close()

        self.assertEqual(len(calls), 2)
        batch_query = json.loads(calls[0].read())["query"]
        single_query = json.loads(calls[1].read())["query"]
        self.assertIn("PullRequestBatch", batch_query)
        self.assertIn("first: 20", batch_query)
        self.assertNotIn("first: 100", batch_query)
        self.assertIn("PullRequestEvents", single_query)
        self.assertIn("first: 100", single_query)
        for pr in prs:
            result = results[pr]
            self.assertIsInstance(result, ghark.models.PollResult)
            assert isinstance(result, ghark.models.PollResult)
            self.assertEqual(result.timeline_cursor, f"c{pr.number}")
            self.assertEqual(result.review_comments, ())
            self.assertEqual(result.review_cursor, cursor)
        self.assertIsInstance(single_err[prs[0]], ghark.gh.GitHubError)

    async def test_observations_paginates_only_busy_pr(self) -> None:
        graphql_queries: list[tuple[str, dict[str, Any]]] = []
        rest_paths: list[str] = []
        updated_at = "2026-01-01T00:00:00Z"

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path != "/graphql":
                rest_paths.append(request.url.path)
                return httpx.Response(200, json=[])
            body = json.loads(request.read())
            query = body["query"]
            variables = body["variables"]
            if "PullRequestBatch" in query:
                graphql_queries.append(("PullRequestBatch", variables))
                return httpx.Response(
                    200,
                    headers={"Date": "Thu, 01 Jan 2026 00:05:00 GMT"},
                    json={
                        "data": {
                            "pr0": {
                                "pullRequest": _pr_payload(
                                    timeline_items={
                                        "nodes": [],
                                        "pageInfo": {
                                            "hasNextPage": False,
                                            "endCursor": "idle-c0",
                                        },
                                    },
                                    updated_at=updated_at,
                                )
                            },
                            "pr1": {
                                "pullRequest": _pr_payload(
                                    timeline_items={
                                        "nodes": [
                                            {
                                                "__typename": "IssueComment",
                                                "fullDatabaseId": "1",
                                                "body": "Page 1",
                                                "url": "https://github.com/owner/repo/pull/2#issuecomment-1",
                                                "author": {"login": "reviewer"},
                                            }
                                        ],
                                        "pageInfo": {
                                            "hasNextPage": True,
                                            "endCursor": "busy-c1",
                                        },
                                    },
                                    updated_at="2026-01-01T00:05:00Z",
                                )
                            },
                        }
                    },
                )
            graphql_queries.append(("PullRequestEvents", variables))
            return httpx.Response(
                200,
                headers={"Date": "Thu, 01 Jan 2026 00:05:01 GMT"},
                json={
                    "data": {
                        "repository": {
                            "pullRequest": _pr_payload(
                                timeline_items={
                                    "nodes": [
                                        {
                                            "__typename": "IssueComment",
                                            "fullDatabaseId": "2",
                                            "body": "Page 2",
                                            "url": "https://github.com/owner/repo/pull/2#issuecomment-2",
                                            "author": {"login": "reviewer"},
                                        }
                                    ],
                                    "pageInfo": {
                                        "hasNextPage": False,
                                        "endCursor": "busy-c2",
                                    },
                                },
                                updated_at="2026-01-01T00:05:00Z",
                            )
                        }
                    }
                },
            )

        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        pr_idle = ghark.models.PullRequestRef("owner", "repo", 1)
        pr_busy = ghark.models.PullRequestRef("owner", "repo", 2)
        watches = [
            ghark.models.WatchState.initial(
                pr_idle, _snapshot(), "idle-c0", cursor, updated_at=updated_at
            ),
            ghark.models.WatchState.initial(
                pr_busy, _snapshot(), "busy-c0", cursor, updated_at=updated_at
            ),
        ]

        client = await _mock_client(respond)
        try:
            results = await client.observations(watches)
        finally:
            await client.close()

        self.assertEqual(
            [name for name, _ in graphql_queries],
            [
                "PullRequestBatch",
                "PullRequestEvents",
            ],
        )
        self.assertEqual(graphql_queries[1][1]["number"], 2)
        self.assertEqual(graphql_queries[1][1]["after"], "busy-c1")
        self.assertEqual(rest_paths, ["/repos/owner/repo/pulls/2/comments"])

        idle_result = results[pr_idle]
        busy_result = results[pr_busy]
        assert isinstance(idle_result, ghark.models.PollResult)
        assert isinstance(busy_result, ghark.models.PollResult)
        self.assertEqual(idle_result.timeline_entries, ())
        self.assertEqual(busy_result.timeline_cursor, "busy-c2")
        self.assertEqual(
            [entry.body for entry in busy_result.timeline_entries],
            ["Page 1", "Page 2"],
        )

    async def test_observations_partial_graphql_error_isolation(self) -> None:
        updated_at = "2026-01-01T00:00:00Z"

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path != "/graphql":
                return httpx.Response(200, json=[])
            return httpx.Response(
                200,
                headers={"Date": "Thu, 01 Jan 2026 00:05:00 GMT"},
                json={
                    "data": {
                        "pr0": {
                            "pullRequest": _pr_payload(
                                timeline_items={
                                    "nodes": [
                                        {
                                            "__typename": "IssueComment",
                                            "fullDatabaseId": "10",
                                            "body": "Please rename.",
                                            "url": "https://github.com/owner/repo/pull/1#issuecomment-10",
                                            "author": {"login": "reviewer"},
                                        }
                                    ],
                                    "pageInfo": {
                                        "hasNextPage": False,
                                        "endCursor": "c1",
                                    },
                                },
                                updated_at="2026-01-01T00:05:00Z",
                            )
                        },
                        "pr1": None,
                    },
                    "errors": [
                        {
                            "message": "Could not resolve to a Repository",
                            "path": ["pr1"],
                        }
                    ],
                },
            )

        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        pr_ok = ghark.models.PullRequestRef("owner", "repo", 1)
        pr_bad = ghark.models.PullRequestRef("owner", "repo", 2)
        state = ghark.session.SessionState(reviewers=frozenset({"reviewer"}))
        state.subscribe(
            ghark.models.WatchState.initial(
                pr_ok, _snapshot(), "c0", cursor, updated_at=updated_at
            ),
        )
        state.subscribe(
            ghark.models.WatchState.initial(
                pr_bad, _snapshot(), "c0", cursor, updated_at=updated_at
            ),
        )

        client = await _mock_client(respond)
        try:
            direct = await client.observations(state.subscriptions())
            self.assertIsInstance(direct[pr_ok], ghark.models.PollResult)
            self.assertIsInstance(direct[pr_bad], ghark.gh.GitHubError)
            self.assertIn("Could not resolve to a Repository", str(direct[pr_bad]))

            poller = ghark.watcher.PullRequestPoller(
                github=client,
                state=state,
                channel=ghark.channel.ClaudeChannel(),
                claude_session=None,
                interval=30,
                batch_window=0,
            )
            with self.assertLogs("ghark", "ERROR") as logs:
                await poller.poll()
        finally:
            await client.close()

        pending = state.flush_pending()
        self.assertEqual([event.pr for event in pending.events], [pr_ok])
        assert isinstance(pending.events[0].detail, ghark.models.CommentDetail)
        self.assertEqual(pending.events[0].detail.body, "Please rename.")
        self.assertIn("owner/repo#2", logs.output[0])
        self.assertIn("Could not resolve to a Repository", logs.output[0])

    async def test_observations_batch_validation_error_isolation_and_single_parse(
        self,
    ) -> None:
        updated_at = "2026-01-01T00:00:00Z"

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path != "/graphql":
                return httpx.Response(200, json=[])
            return httpx.Response(
                200,
                headers={"Date": "Thu, 01 Jan 2026 00:05:00 GMT"},
                json={
                    "data": {
                        "pr0": {"pullRequest": "not-an-object"},
                        "pr1": {
                            "pullRequest": _pr_payload(
                                timeline_items={
                                    "nodes": [
                                        {
                                            "__typename": "IssueComment",
                                            "fullDatabaseId": "42",
                                            "body": "Looks good!",
                                            "url": "https://github.com/owner/repo/pull/2#issuecomment-42",
                                            "author": {"login": "reviewer"},
                                        }
                                    ],
                                    "pageInfo": {
                                        "hasNextPage": False,
                                        "endCursor": "c1",
                                    },
                                },
                                updated_at="2026-01-01T00:05:00Z",
                            )
                        },
                    }
                },
            )

        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        pr_bad = ghark.models.PullRequestRef("owner", "repo", 1)
        pr_ok = ghark.models.PullRequestRef("owner", "repo", 2)
        watches = [
            ghark.models.WatchState.initial(
                pr, _snapshot(), "c0", cursor, updated_at=updated_at
            )
            for pr in (pr_bad, pr_ok)
        ]

        client = await _mock_client(respond)
        try:
            with unittest.mock.patch(
                "ghark.gh.client.gql_parse_pull_request",
                wraps=ghark.gh.schema.gql_parse_pull_request,
            ) as parse_spy:
                results = await client.observations(watches)
        finally:
            await client.close()

        self.assertEqual(parse_spy.call_count, 2)
        self.assertIsInstance(results[pr_bad], ghark.gh.GitHubError)
        assert isinstance(results[pr_bad], ghark.gh.GitHubError)
        self.assertIsInstance(results[pr_bad].__cause__, ValidationError)
        self.assertIsInstance(results[pr_ok], ghark.models.PollResult)
        assert isinstance(results[pr_ok], ghark.models.PollResult)
        self.assertEqual(len(results[pr_ok].timeline_entries), 1)

    async def test_observations_batch_isolates_failed_checks_502_to_one_pr(
        self,
    ) -> None:
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        updated_at = "2026-01-01T00:00:00Z"
        pr1 = ghark.models.PullRequestRef("owner", "repo", 1)
        pr2 = ghark.models.PullRequestRef("owner", "repo", 2)

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path != "/graphql":
                return httpx.Response(200, json=[])
            payload = json.loads(request.read())
            query = payload["query"]
            if "PullRequestFailedChecks" in query:
                if payload["variables"]["number"] == 1:
                    return httpx.Response(502)
                return httpx.Response(
                    200, json={"data": {"repository": {"pullRequest": "not-a-dict"}}}
                )
            pr1_record = _pr_payload(
                timeline_items={
                    "nodes": [],
                    "pageInfo": {"hasNextPage": False, "endCursor": "c1"},
                },
                updated_at=updated_at,
            )
            pr1_record["headRefOid"] = "sha-fail-1"
            pr1_record["commits"] = {
                "nodes": [{"commit": {"statusCheckRollup": {"state": "FAILURE"}}}]
            }
            pr2_record = _pr_payload(
                timeline_items={
                    "nodes": [],
                    "pageInfo": {"hasNextPage": False, "endCursor": "c2"},
                },
                updated_at=updated_at,
            )
            pr2_record["headRefOid"] = "sha-fail-2"
            pr2_record["commits"] = {
                "nodes": [{"commit": {"statusCheckRollup": {"state": "FAILURE"}}}]
            }
            return httpx.Response(
                200,
                headers={"Date": "Thu, 01 Jan 2026 00:05:00 GMT"},
                json={
                    "data": {
                        "pr0": {"pullRequest": pr1_record},
                        "pr1": {"pullRequest": pr2_record},
                    }
                },
            )

        watches = [
            ghark.models.WatchState.initial(
                pr,
                dataclasses.replace(
                    _snapshot(),
                    head_oid="sha-ok",
                    checks=ghark.models.CheckState.SUCCESS,
                ),
                "c0",
                cursor,
                updated_at=updated_at,
            )
            for pr in (pr1, pr2)
        ]

        client = await _mock_client(respond)
        try:
            with self.assertLogs("ghark", "WARNING") as logs:
                results = await client.observations(watches)
        finally:
            await client.close()

        self.assertIsInstance(results[pr1], ghark.gh.GitHubError)
        assert isinstance(results[pr1], ghark.gh.GitHubError)
        self.assertTrue(results[pr1].transient)
        self.assertIsInstance(results[pr2], ghark.models.PollResult)
        assert isinstance(results[pr2], ghark.models.PollResult)
        self.assertEqual(results[pr2].failed_checks, ())
        self.assertTrue(any("owner/repo#2" in msg for msg in logs.output))

    async def test_observations_http_failure_and_untargeted_error_fallback(
        self,
    ) -> None:
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        pr0 = ghark.models.PullRequestRef("owner", "repo", 1)
        pr1 = ghark.models.PullRequestRef("owner", "repo", 2)
        updated_at = "2026-01-01T00:00:00Z"
        watches = [
            ghark.models.WatchState.initial(
                pr, _snapshot(), "c0", cursor, updated_at=updated_at
            )
            for pr in (pr0, pr1)
        ]

        # HTTP error on batch records GitHubError for all watches without N retries.
        http_calls = 0

        def fail_http(request: httpx.Request) -> httpx.Response:
            nonlocal http_calls
            http_calls += 1
            return httpx.Response(503)

        failing_client = await _mock_client(fail_http)
        try:
            failed = await failing_client.observations(watches)
        finally:
            await failing_client.close()
        self.assertEqual(http_calls, 1)
        self.assertIsInstance(failed[pr0], ghark.gh.GitHubError)
        self.assertIsInstance(failed[pr1], ghark.gh.GitHubError)

        # Untargeted GraphQL error with no usable data falls back to per-PR queries.
        fallback_queries: list[str] = []

        def fallback_respond(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.read())
            if "PullRequestBatch" in body["query"]:
                fallback_queries.append("PullRequestBatch")
                return httpx.Response(
                    200,
                    json={
                        "data": None,
                        "errors": [{"message": "Query complexity exceeded"}],
                    },
                )
            fallback_queries.append(f"PullRequestEvents:{body['variables']['number']}")
            if body["variables"]["number"] == 2:
                return httpx.Response(
                    200, json={"errors": [{"message": "PR 2 denied"}]}
                )
            return httpx.Response(
                200,
                headers={"Date": "Thu, 01 Jan 2026 00:05:00 GMT"},
                json={
                    "data": {
                        "repository": {
                            "pullRequest": _pr_payload(
                                timeline_items={
                                    "nodes": [],
                                    "pageInfo": {
                                        "hasNextPage": False,
                                        "endCursor": "c1",
                                    },
                                },
                                updated_at=updated_at,
                            )
                        }
                    }
                },
            )

        fallback_client = await _mock_client(fallback_respond)
        try:
            with self.assertLogs("ghark", "WARNING"):
                recovered = await fallback_client.observations(watches)
        finally:
            await fallback_client.close()

        self.assertEqual(
            fallback_queries,
            ["PullRequestBatch", "PullRequestEvents:1", "PullRequestEvents:2"],
        )
        self.assertIsInstance(recovered[pr0], ghark.models.PollResult)
        self.assertIsInstance(recovered[pr1], ghark.gh.GitHubError)
        self.assertIn("PR 2 denied", str(recovered[pr1]))

    async def test_observations_chunks_watches_by_batch_size(self) -> None:
        batch_sizes: list[int] = []
        updated_at = "2026-01-01T00:00:00Z"

        def respond(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.read())
            self.assertIn("PullRequestBatch", body["query"])
            count = sum(1 for key in body["variables"] if key.startswith("number"))
            batch_sizes.append(count)
            data = {
                f"pr{i}": {
                    "pullRequest": _pr_payload(
                        timeline_items={
                            "nodes": [],
                            "pageInfo": {
                                "hasNextPage": False,
                                "endCursor": f"c{body['variables'][f'number{i}']}",
                            },
                        },
                        updated_at=updated_at,
                    )
                }
                for i in range(count)
            }
            return httpx.Response(
                200,
                headers={"Date": "Thu, 01 Jan 2026 00:05:00 GMT"},
                json={"data": data},
            )

        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        prs = [ghark.models.PullRequestRef("owner", "repo", n) for n in (1, 2, 3)]
        watches = [
            ghark.models.WatchState.initial(
                pr, _snapshot(), f"c{pr.number}", cursor, updated_at=updated_at
            )
            for pr in prs
        ]

        client = await _mock_client(respond)
        try:
            with unittest.mock.patch.object(ghark.gh.client, "_BATCH_QUERY_SIZE", 2):
                results = await client.observations(watches)
        finally:
            await client.close()

        self.assertEqual(batch_sizes, [2, 1])
        self.assertEqual(set(results), set(prs))
        for pr in prs:
            self.assertIsInstance(results[pr], ghark.models.PollResult)

    def test_retry_after_seconds_parses_rate_limit_headers(self) -> None:
        now = datetime.datetime(2026, 1, 1, 0, 0, 0, tzinfo=datetime.UTC).timestamp()

        self.assertEqual(
            ghark.gh.client._retry_after_seconds(
                httpx.Response(429, headers={"Retry-After": "  90  "}), now=now
            ),
            90.0,
        )
        self.assertEqual(
            ghark.gh.client._retry_after_seconds(
                httpx.Response(429, headers={"Retry-After": "12.5"}), now=now
            ),
            12.5,
        )
        self.assertEqual(
            ghark.gh.client._retry_after_seconds(
                httpx.Response(429, headers={"Retry-After": "0"}), now=now
            ),
            0.0,
        )
        self.assertEqual(
            ghark.gh.client._retry_after_seconds(
                httpx.Response(
                    429, headers={"Retry-After": "Thu, 01 Jan 2026 00:02:00 GMT"}
                ),
                now=now,
            ),
            120.0,
        )
        # Naive HTTP-date (no timezone) is treated as UTC.
        self.assertEqual(
            ghark.gh.client._retry_after_seconds(
                httpx.Response(
                    429, headers={"Retry-After": "  Thu, 01 Jan 2026 00:02:00 -0000  "}
                ),
                now=now,
            ),
            120.0,
        )
        # Default clock uses the response's HTTP Date header, not local time.
        self.assertEqual(
            ghark.gh.client._retry_after_seconds(
                httpx.Response(
                    403,
                    headers={
                        "Date": "Thu, 01 Jan 2026 00:00:00 GMT",
                        "X-RateLimit-Remaining": " 0 ",
                        "X-RateLimit-Reset": f" {int(now + 45)} ",
                    },
                )
            ),
            46.0,
        )
        self.assertEqual(
            ghark.gh.client._retry_after_seconds(
                httpx.Response(
                    429, headers={"Retry-After": "Wed, 31 Dec 2025 23:59:00 GMT"}
                ),
                now=now,
            ),
            0.0,
        )
        # force_reset=True honors X-RateLimit-Reset even when Remaining is non-zero.
        self.assertEqual(
            ghark.gh.client._retry_after_seconds(
                httpx.Response(
                    200,
                    headers={
                        "Date": "Thu, 01 Jan 2026 00:00:00 GMT",
                        "X-RateLimit-Remaining": "5",
                        "X-RateLimit-Reset": str(int(now + 45)),
                    },
                ),
                force_reset=True,
            ),
            46.0,
        )
        self.assertEqual(
            ghark.gh.client._retry_after_seconds(
                httpx.Response(
                    403,
                    headers={
                        "X-RateLimit-Remaining": "0",
                        "X-RateLimit-Reset": str(int(now - 10)),
                    },
                ),
                now=now,
            ),
            1.0,
        )
        for headers in (
            {},
            {"X-RateLimit-Remaining": "10", "X-RateLimit-Reset": str(int(now + 45))},
            {"X-RateLimit-Remaining": "0"},
            {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "not-a-number"},
            {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "-10"},
            {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "nan"},
            {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "inf"},
            {"Retry-After": "-5"},
            {"Retry-After": "nan"},
            {"Retry-After": "inf"},
            {"Retry-After": "not-a-date"},
            {"Retry-After": "   "},
        ):
            with self.subTest(headers=headers):
                self.assertIsNone(
                    ghark.gh.client._retry_after_seconds(
                        httpx.Response(403, headers=headers), now=now
                    )
                )

    async def test_http_errors_populate_retry_after_transient_and_rate_limited(
        self,
    ) -> None:
        now = 1_767_225_600.0
        server_date = "Thu, 01 Jan 2026 00:00:00 GMT"
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        watch = ghark.models.WatchState.initial(
            pr, _snapshot(), "c0", cursor, updated_at="2026-01-01T00:00:00Z"
        )

        cases: list[tuple[str, httpx.Response, float | None, bool, bool]] = [
            (
                "429_retry_after",
                httpx.Response(429, headers={"Date": server_date, "Retry-After": "90"}),
                90.0,
                True,
                True,
            ),
            (
                "403_ratelimit_reset",
                httpx.Response(
                    403,
                    headers={
                        "Date": server_date,
                        "X-RateLimit-Remaining": "0",
                        "X-RateLimit-Reset": str(int(now + 60)),
                    },
                ),
                61.0,
                True,
                True,
            ),
            (
                "403_ratelimit_body",
                httpx.Response(
                    403,
                    headers={"Date": server_date},
                    json={"message": "API rate limit exceeded"},
                ),
                None,
                True,
                True,
            ),
            (
                "403_forbidden",
                httpx.Response(403, json={"message": "Resource not accessible"}),
                None,
                False,
                False,
            ),
            (
                "502_bad_gateway",
                httpx.Response(502),
                None,
                True,
                False,
            ),
            (
                "503_retry_after",
                httpx.Response(503, headers={"Retry-After": "45"}),
                45.0,
                True,
                False,
            ),
            (
                "404_not_found",
                httpx.Response(404),
                None,
                False,
                False,
            ),
        ]

        for (
            label,
            response,
            expected_retry,
            expected_transient,
            expected_rate_limited,
        ) in cases:
            with self.subTest(case=label):
                client = await _mock_client(lambda _, resp=response: resp)
                try:
                    with self.assertRaises(ghark.gh.GitHubError) as ctx:
                        await client.observation(watch)
                finally:
                    await client.close()
                self.assertEqual(ctx.exception.retry_after, expected_retry)
                self.assertIs(ctx.exception.transient, expected_transient)
                self.assertIs(ctx.exception.rate_limited, expected_rate_limited)
                self.assertNotIn("test-token", str(ctx.exception))

        # REST review comment request propagates the same error metadata.
        def rest_429(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/graphql":
                return httpx.Response(
                    200,
                    headers={"Date": "Thu, 01 Jan 2026 00:01:00 GMT"},
                    json={
                        "data": {
                            "repository": {
                                "pullRequest": _pr_payload(
                                    timeline_items={
                                        "nodes": [],
                                        "pageInfo": {
                                            "hasNextPage": False,
                                            "endCursor": "c1",
                                        },
                                    },
                                    updated_at="2026-01-01T00:01:00Z",
                                )
                            }
                        }
                    },
                )
            return httpx.Response(429, headers={"Retry-After": "75"})

        rest_client = await _mock_client(rest_429)
        try:
            with self.assertRaises(ghark.gh.GitHubError) as ctx:
                await rest_client.observation(watch)
        finally:
            await rest_client.close()
        self.assertEqual(ctx.exception.retry_after, 75.0)
        self.assertTrue(ctx.exception.transient)
        self.assertTrue(ctx.exception.rate_limited)

        # Transport errors are marked transient without retry_after or rate_limited.
        def fail_transport(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        transport_client = await _mock_client(fail_transport)
        try:
            with self.assertRaises(ghark.gh.GitHubError) as ctx:
                await transport_client.observation(watch)
        finally:
            await transport_client.close()
        self.assertIsNone(ctx.exception.retry_after)
        self.assertTrue(ctx.exception.transient)
        self.assertFalse(ctx.exception.rate_limited)

    async def test_graphql_rate_limited_does_not_fall_back_to_per_pr_calls(
        self,
    ) -> None:
        now = 1_767_225_600.0
        server_date = "Thu, 01 Jan 2026 00:00:00 GMT"
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        prs = [ghark.models.PullRequestRef("owner", "repo", n) for n in (1, 2, 3)]
        watches = [
            ghark.models.WatchState.initial(
                pr, _snapshot(), "c0", cursor, updated_at="2026-01-01T00:00:00Z"
            )
            for pr in prs
        ]

        # GraphQL RATE_LIMITED with non-zero X-RateLimit-Remaining still honors Reset
        # against the server's HTTP Date clock.
        def rate_limited_response(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={
                    "Date": server_date,
                    "X-RateLimit-Remaining": "5",
                    "X-RateLimit-Reset": str(int(now + 120)),
                },
                json={
                    "errors": [
                        {
                            "type": "RATE_LIMITED",
                            "message": "API rate limit already exceeded for user ID 1.",
                        }
                    ]
                },
            )

        single_client = await _mock_client(rate_limited_response)
        try:
            with self.assertRaises(ghark.gh.GitHubError) as ctx:
                await single_client.observation(watches[0])
        finally:
            await single_client.close()
        self.assertEqual(ctx.exception.retry_after, 121.0)
        self.assertTrue(ctx.exception.transient)
        self.assertTrue(ctx.exception.rate_limited)
        self.assertIn("API rate limit already exceeded", str(ctx.exception))

        # Batch observations() must NOT fall back to N per-PR queries or extra chunks.
        calls = 0

        def counting_rate_limit(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return rate_limited_response(request)

        batch_client = await _mock_client(counting_rate_limit)
        try:
            with unittest.mock.patch.object(ghark.gh.client, "_BATCH_QUERY_SIZE", 2):
                results = await batch_client.observations(watches)
        finally:
            await batch_client.close()

        self.assertEqual(calls, 1)
        for pr in prs:
            err = results[pr]
            self.assertIsInstance(err, ghark.gh.GitHubError)
            assert isinstance(err, ghark.gh.GitHubError)
            self.assertEqual(err.retry_after, 121.0)
            self.assertTrue(err.transient)
            self.assertTrue(err.rate_limited)

        # Message-only GraphQL rate limit (without type=RATE_LIMITED) is also matched.
        msg_client = await _mock_client(
            lambda _: httpx.Response(
                200,
                headers={
                    "Date": server_date,
                    "X-RateLimit-Remaining": "3",
                    "X-RateLimit-Reset": str(int(now + 30)),
                },
                json={
                    "errors": [{"message": "You have exceeded a secondary rate limit."}]
                },
            )
        )
        try:
            with self.assertRaises(ghark.gh.GitHubError) as ctx:
                await msg_client.observation(watches[0])
        finally:
            await msg_client.close()
        self.assertTrue(ctx.exception.rate_limited)
        self.assertEqual(ctx.exception.retry_after, 31.0)

    def _sample_watches(
        self,
    ) -> tuple[list[ghark.models.PullRequestRef], list[ghark.models.WatchState]]:
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        prs = [ghark.models.PullRequestRef("owner", "repo", n) for n in (1, 2, 3, 4)]
        watches = [
            ghark.models.WatchState.initial(
                pr, _snapshot(), "c0", cursor, updated_at="2026-01-01T00:00:00Z"
            )
            for pr in prs
        ]
        return prs, watches

    def _assert_rate_limited(
        self,
        results: dict[ghark.models.PullRequestRef, Any],
        prs: list[ghark.models.PullRequestRef],
        *,
        retry_after: float | None,
    ) -> None:
        for pr in prs:
            err = results[pr]
            self.assertIsInstance(err, ghark.gh.GitHubError)
            assert isinstance(err, ghark.gh.GitHubError)
            self.assertTrue(err.rate_limited)
            self.assertEqual(err.retry_after, retry_after)

    async def test_secondary_403_and_chunk_502_short_circuit_chunks(self) -> None:
        prs, watches = self._sample_watches()

        # 1. 403 secondary rate limit (body only, no Retry-After/Reset) aborts chunk 2.
        calls_403 = 0

        def secondary_403(request: httpx.Request) -> httpx.Response:
            nonlocal calls_403
            calls_403 += 1
            return httpx.Response(
                403, json={"message": "You have exceeded a secondary rate limit"}
            )

        client_403 = await _mock_client(secondary_403)
        try:
            with unittest.mock.patch.object(ghark.gh.client, "_BATCH_QUERY_SIZE", 2):
                res_403 = await client_403.observations(watches)
        finally:
            await client_403.close()
        self.assertEqual(calls_403, 1)
        self._assert_rate_limited(res_403, prs, retry_after=None)

        # 2. Chunk-level transient 502 aborts subsequent chunks.
        outage_calls = 0

        def chunk_502(request: httpx.Request) -> httpx.Response:
            nonlocal outage_calls
            outage_calls += 1
            return httpx.Response(502)

        outage_client = await _mock_client(chunk_502)
        try:
            with unittest.mock.patch.object(ghark.gh.client, "_BATCH_QUERY_SIZE", 2):
                res_outage = await outage_client.observations(watches)
        finally:
            await outage_client.close()
        self.assertEqual(outage_calls, 1)
        for pr in prs:
            self.assertIs(res_outage[pr], res_outage[prs[0]])

    async def test_mid_batch_rest_and_failed_checks_rate_limits_short_circuit(
        self,
    ) -> None:
        prs, watches = self._sample_watches()

        # 1. REST 429 in _finish_observation() short-circuits remaining PRs & chunks.
        rest_paths: list[str] = []
        gql_calls = 0

        def rest_limit_mid_batch(request: httpx.Request) -> httpx.Response:
            nonlocal gql_calls
            if request.url.path == "/graphql":
                gql_calls += 1
                body = json.loads(request.read())
                count = sum(1 for k in body["variables"] if k.startswith("number"))
                data = {
                    f"pr{i}": {
                        "pullRequest": _pr_payload(
                            timeline_items={
                                "nodes": [],
                                "pageInfo": {"hasNextPage": False, "endCursor": "c1"},
                            },
                            updated_at="2026-01-01T00:05:00Z",
                        )
                    }
                    for i in range(count)
                }
                return httpx.Response(
                    200,
                    headers={"Date": "Thu, 01 Jan 2026 00:05:00 GMT"},
                    json={"data": data},
                )
            rest_paths.append(request.url.path)
            if request.url.path.endswith("/pulls/1/comments"):
                return httpx.Response(200, json=[])
            return httpx.Response(429, headers={"Retry-After": "60"})

        rest_client = await _mock_client(rest_limit_mid_batch)
        try:
            with unittest.mock.patch.object(ghark.gh.client, "_BATCH_QUERY_SIZE", 3):
                res_rest = await rest_client.observations(watches)
        finally:
            await rest_client.close()
        self.assertEqual(gql_calls, 1)
        self.assertEqual(
            rest_paths,
            [
                "/repos/owner/repo/pulls/1/comments",
                "/repos/owner/repo/pulls/2/comments",
            ],
        )
        self.assertIsInstance(res_rest[prs[0]], ghark.models.PollResult)
        self._assert_rate_limited(res_rest, prs[1:], retry_after=60.0)
        self.assertIs(res_rest[prs[1]], res_rest[prs[2]])
        self.assertIs(res_rest[prs[1]], res_rest[prs[3]])

        # 2. Rate limit inside _failed_checks_for() re-raises and short-circuits chunks.
        fc_calls = 0

        def failed_checks_429(request: httpx.Request) -> httpx.Response:
            nonlocal fc_calls
            fc_calls += 1
            body = json.loads(request.read())
            if "PullRequestFailedChecks" in body["query"]:
                return httpx.Response(429, headers={"Retry-After": "45"})
            count = sum(1 for k in body["variables"] if k.startswith("number"))
            data = {}
            for i in range(count):
                pr_rec = _pr_payload(
                    timeline_items={
                        "nodes": [],
                        "pageInfo": {"hasNextPage": False, "endCursor": "c1"},
                    },
                    updated_at="2026-01-01T00:00:00Z",
                )
                pr_rec["commits"] = {
                    "nodes": [{"commit": {"statusCheckRollup": {"state": "FAILURE"}}}]
                }
                data[f"pr{i}"] = {"pullRequest": pr_rec}
            return httpx.Response(
                200,
                headers={"Date": "Thu, 01 Jan 2026 00:05:00 GMT"},
                json={"data": data},
            )

        fc_client = await _mock_client(failed_checks_429)
        try:
            with unittest.mock.patch.object(ghark.gh.client, "_BATCH_QUERY_SIZE", 2):
                res_fc = await fc_client.observations(watches)
        finally:
            await fc_client.close()
        # 1 batch call + 1 failed-checks call for PR 1 -> aborts PRs 2, 3, 4.
        self.assertEqual(fc_calls, 2)
        self._assert_rate_limited(res_fc, prs, retry_after=45.0)

    async def test_fallback_rate_limit_short_circuits_chunks(self) -> None:
        prs, watches = self._sample_watches()
        fallback_calls = 0

        def fallback_429(request: httpx.Request) -> httpx.Response:
            nonlocal fallback_calls
            fallback_calls += 1
            body = json.loads(request.read())
            if "PullRequestBatch" in body["query"]:
                return httpx.Response(
                    200,
                    json={"data": None, "errors": [{"message": "Complexity exceeded"}]},
                )
            return httpx.Response(429, headers={"Retry-After": "30"})

        fb_client = await _mock_client(fallback_429)
        try:
            with (
                unittest.mock.patch.object(ghark.gh.client, "_BATCH_QUERY_SIZE", 2),
                self.assertLogs("ghark", "WARNING"),
            ):
                res_fb = await fb_client.observations(watches)
        finally:
            await fb_client.close()
        # 1 batch call + 1 fallback call for PR 1 -> aborts PRs 2, 3, 4.
        self.assertEqual(fallback_calls, 2)
        self._assert_rate_limited(res_fb, prs, retry_after=30.0)
        for pr in prs:
            self.assertIs(res_fb[pr], res_fb[prs[0]])

    async def test_pagination_non_advancing_cursor_and_null_error_message(self) -> None:
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        cursor = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        watch = ghark.models.WatchState.initial(
            pr, _snapshot(), "c0", cursor, updated_at="2026-01-01T00:00:00Z"
        )

        # GraphQL error with {"message": None} raises GitHubError, not TypeError.
        null_msg_client = await _mock_client(
            lambda _: httpx.Response(200, json={"errors": [{"message": None}]})
        )
        try:
            with self.assertRaises(ghark.gh.GitHubError) as ctx:
                await null_msg_client.observation(watch)
        finally:
            await null_msg_client.close()
        self.assertIn("GraphQL error", str(ctx.exception))

        # Timeline pagination with missing or repeated endCursor raises GitHubError.
        for bad_cursor in (None, "", "c0"):
            with self.subTest(timeline_cursor=bad_cursor):
                client = await _mock_client(
                    lambda _, end=bad_cursor: httpx.Response(
                        200,
                        json={
                            "data": {
                                "repository": {
                                    "pullRequest": _pr_payload(
                                        timeline_items={
                                            "nodes": [],
                                            "pageInfo": {
                                                "hasNextPage": True,
                                                "endCursor": end,
                                            },
                                        }
                                    )
                                }
                            }
                        },
                    )
                )
                try:
                    with self.assertRaisesRegex(
                        ghark.gh.GitHubError, "cursor did not advance"
                    ):
                        await client.observation(watch)
                finally:
                    await client.close()

        # viewer_pull_requests() with missing or repeated endCursor raises GitHubError.
        for pages in (
            [{"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": None}}],
            [
                {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "p1"}},
                {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "p1"}},
            ],
        ):
            with self.subTest(viewer_pages=pages):
                page_iter = iter(pages)
                client = await _mock_client(
                    lambda _, it=page_iter: httpx.Response(
                        200, json={"data": {"viewer": {"pullRequests": next(it)}}}
                    )
                )
                try:
                    with self.assertRaisesRegex(
                        ghark.gh.GitHubError, "cursor did not advance"
                    ):
                        await client.viewer_pull_requests()
                finally:
                    await client.close()


class RecordedGitHubTests(unittest.IsolatedAsyncioTestCase):
    """Drive the poll path with responses recorded from cli/cli#9000."""

    PR = ghark.models.PullRequestRef("cli", "cli", 9000)
    SUBSCRIBED_AT = datetime.datetime(2024, 4, 29, tzinfo=datetime.UTC)

    async def test_recorded_poll_reaches_channel_message(self) -> None:
        state = ghark.session.SessionState(reviewers=frozenset({"williammartin"}))
        result = await self._observe(_fixture("cli_cli_9000_events.json"), state)

        watch = state.watch(self.PR)
        assert watch is not None
        events = state.record_poll(watch, result)
        (message,) = ghark.channel.ChannelMessage.from_events(events)

        kind = ghark.models.ActivityKind
        self.assertEqual(
            [(event.kind, event.actor, event.actionable) for event in events],
            [
                (kind.COMMIT, "Andy Feller", False),
                (kind.REVIEW, "steiza", False),
                (kind.COMMENT, "andyfeller", False),
                (kind.COMMENT, "williammartin", True),
                (kind.COMMENT, "andyfeller", False),
                (kind.COMMIT, "Andy Feller", False),
                (kind.REVIEW, "williammartin", True),
                (kind.COMMIT, "Andy Feller", False),
                (kind.REVIEW, "williammartin", True),
                (kind.MERGED, "andyfeller", False),
                (kind.THREAD_COMMENT, "williammartin", True),
                (kind.THREAD_COMMENT, "williammartin", True),
            ],
        )
        self.assertEqual(
            result.timeline_cursor, "Y3Vyc29yOnYyOpPPAAABjyqkHvABqzEyNjQ1NzYyOTcx"
        )
        self.assertIsNone(state.watch(self.PR))
        self.assertEqual(message.event_count, 12)
        self.assertTrue(
            message.content.startswith(
                "cli/cli#9000: proof of concept for flag-level disable auth check\n"
                "commit: proof of concept for flag-level disable auth check "
                "(by Andy Feller); review: APPROVED: This looks like a workable "
                "alternative to #8995 to me! (by steiza);"
            )
        )
        self.assertIn("\nhttps://github.com/cli/cli/pull/9000\n", message.content)
        self.assertEqual(result.failed_checks, ())

        first_comment, second_comment = result.review_comments
        self.assertEqual(first_comment.path, "pkg/cmd/attestation/verify/verify.go")
        self.assertEqual(first_comment.line, 130)
        self.assertIsNone(first_comment.in_reply_to_id)
        self.assertEqual(
            first_comment.url,
            "https://github.com/cli/cli/pull/9000#discussion_r1583153997",
        )
        self.assertFalse(first_comment.diff_hunk.startswith("…\n"))
        self.assertTrue(
            first_comment.diff_hunk.endswith(
                'cmdutil.DisableAuthCheckFlag(verifyCmd.Flags().Lookup("bundle"))'
            )
        )

        self.assertEqual(second_comment.path, "pkg/cmdutil/auth_check_test.go")
        self.assertEqual(second_comment.line, 113)
        self.assertIsNone(second_comment.in_reply_to_id)
        self.assertEqual(
            second_comment.url,
            "https://github.com/cli/cli/pull/9000#discussion_r1583234287",
        )

        # pending_events exposes rich context while ChannelMessage stays brief.
        drained = ghark.server.SessionService(
            state,
            _QuietGitHub(),  # type: ignore[arg-type]
        ).pending_events()
        self.assertEqual(drained["dropped_events"], 0)
        self.assertEqual(len(drained["events"]), 12)
        base_keys = {"pr", "url", "title", "kind", "summary", "actor", "actionable"}
        self.assertEqual(set(drained["events"][0]), base_keys)
        self.assertEqual(set(drained["events"][9]), base_keys)

        review_dict = drained["events"][1]
        self.assertEqual(review_dict["review_state"], "APPROVED")
        self.assertEqual(
            review_dict["body"],
            "This looks like a workable alternative to #8995 to me!",
        )

        first_thread, second_thread = drained["events"][10], drained["events"][11]
        self.assertEqual(first_thread["comment_id"], 1583153997)
        self.assertEqual(first_thread["review_id"], 2028628010)
        self.assertEqual(first_thread["path"], "pkg/cmd/attestation/verify/verify.go")
        self.assertEqual(first_thread["line"], 130)
        self.assertEqual(
            first_thread["comment_url"],
            "https://github.com/cli/cli/pull/9000#discussion_r1583153997",
        )
        self.assertIn("```go\r\nfunc TestVerifyCmdAuthChecks", first_thread["body"])
        self.assertEqual(
            first_thread["diff_hunk"],
            ghark.models.bound_diff_hunk(first_comment.diff_hunk),
        )
        self.assertNotIn("in_reply_to_id", first_thread)

        self.assertEqual(second_thread["comment_id"], 1583234287)
        self.assertEqual(second_thread["review_id"], 2028628010)
        self.assertEqual(second_thread["path"], "pkg/cmdutil/auth_check_test.go")
        self.assertEqual(second_thread["line"], 113)
        self.assertEqual(
            second_thread["body"], "Lol not suspicious of coupling at all."
        )
        self.assertEqual(
            second_thread["diff_hunk"],
            ghark.models.bound_diff_hunk(second_comment.diff_hunk),
        )
        self.assertTrue(second_thread["diff_hunk"].startswith("…\n"))
        self.assertEqual(len(second_thread["diff_hunk"].splitlines()), 21)
        self.assertTrue(
            second_thread["diff_hunk"].endswith(
                "// IsAuthCheckEnabled assumes commands under test are subcommands"
            )
        )
        self.assertNotIn(first_thread["body"], message.content)
        self.assertNotIn("The alternative here is to check", message.content)
        self.assertNotIn(first_thread["diff_hunk"], message.content)
        self.assertNotIn(second_thread["diff_hunk"], message.content)

    async def test_unknown_timeline_item_does_not_block_cursor(self) -> None:
        payload = _fixture("cli_cli_9000_events.json")
        timeline = payload["data"]["repository"]["pullRequest"]["timelineItems"]
        timeline["nodes"].insert(1, {"__typename": "HeadRefForcePushedEvent"})
        state = ghark.session.SessionState()

        with self.assertLogs("ghark", "WARNING") as logs:
            result = await self._observe(payload, state)

        self.assertEqual(len(result.timeline_entries), 11)
        self.assertEqual(result.timeline_cursor, timeline["pageInfo"]["endCursor"])
        self.assertIn("HeadRefForcePushedEvent", logs.output[0])

    async def _observe(
        self, events_payload: dict[str, Any], state: ghark.session.SessionState
    ) -> ghark.models.PollResult:
        """Subscribe to the recorded PR while it was open, then poll it once."""

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/graphql":
                return httpx.Response(200, json=events_payload)
            return httpx.Response(
                200, json=_fixture("cli_cli_9000_review_comments.json")
            )

        parsed_record = ghark.gh.gql_parse_pull_request(events_payload["data"])
        assert parsed_record is not None
        open_snapshot = dataclasses.replace(
            parsed_record.to_snapshot(),
            status=ghark.models.PullRequestStatus.OPEN,
        )
        state.subscribe(
            ghark.models.WatchState.initial(
                self.PR, open_snapshot, None, self.SUBSCRIBED_AT
            )
        )
        watch = state.watch(self.PR)
        assert watch is not None
        client = await _mock_client(respond)
        try:
            return await client.observation(watch)
        finally:
            await client.close()


class RecordedPendingReviewTests(unittest.IsolatedAsyncioTestCase):
    """Drive a review recorded on david-kraemer/ghark#1.

    The review was started, leaving it pending, before the subscription and
    submitted after it. Its inline comment predates the subscription.
    """

    PR = ghark.models.PullRequestRef("david-kraemer", "ghark", 1)

    async def test_review_pending_at_subscription_reports_its_comments(
        self,
    ) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/graphql":
                if "PullRequestEvents" in request.read().decode():
                    return httpx.Response(
                        200, json=_fixture("david_kraemer_ghark_1_events.json")
                    )
                return httpx.Response(
                    200, json=_fixture("david_kraemer_ghark_1_baseline.json")
                )
            return httpx.Response(
                200, json=_fixture("david_kraemer_ghark_1_review_comments.json")
            )

        state = ghark.session.SessionState(reviewers=frozenset({"david-kraemer"}))
        client = await _mock_client(respond)
        try:
            watch = await client.baseline(self.PR)
            state.subscribe(watch)
            result = await client.observation(watch)
        finally:
            await client.close()
        events = state.record_poll(watch, result)

        self.assertEqual(watch.cursors.pending_review_ids, frozenset({5697166279}))
        self.assertEqual(
            [(event.kind, event.summary, event.actionable) for event in events],
            [
                (
                    ghark.models.ActivityKind.REVIEW,
                    "COMMENTED: Review started before subscription.",
                    True,
                ),
                (
                    ghark.models.ActivityKind.THREAD_COMMENT,
                    "Inline comment made before subscription.",
                    True,
                ),
            ],
        )
        (comment,) = result.review_comments
        self.assertEqual(comment.comment_id, 4411924326)
        self.assertEqual(comment.review_id, 5697166279)
        self.assertEqual(comment.path, "SCRATCH.txt")
        self.assertEqual(comment.line, 1)
        self.assertEqual(comment.diff_hunk, "@@ -0,0 +1 @@\n+scratch")
        self.assertIsNone(comment.in_reply_to_id)
        self.assertEqual(
            comment.url,
            "https://github.com/david-kraemer/ghark/pull/1#discussion_r4411924326",
        )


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


class PollerWakeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        patcher = unittest.mock.patch.dict(
            os.environ, {"XDG_STATE_HOME": directory.name}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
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

        poll = asyncio.create_task(poller.poll())
        await asyncio.sleep(0.01)
        ghark.server.SessionService(
            state,
            _QuietGitHub(),  # type: ignore[arg-type]
            "s1",
        ).pending_events()
        await poll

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


class _SingleObservationGitHub:
    async def viewer_login(self) -> str:
        return "reviewer"

    async def observation(
        self, watch: ghark.models.WatchState
    ) -> ghark.models.PollResult:
        raise NotImplementedError

    async def observations(
        self, watches: Sequence[ghark.models.WatchState]
    ) -> dict[ghark.models.PullRequestRef, ghark.models.PollResult | Exception]:
        results: dict[
            ghark.models.PullRequestRef, ghark.models.PollResult | Exception
        ] = {}
        for watch in watches:
            try:
                results[watch.pr] = await self.observation(watch)
            except Exception as exc:
                results[watch.pr] = exc
        return results


class _QuietGitHub(_SingleObservationGitHub):
    async def observation(
        self, watch: ghark.models.WatchState
    ) -> ghark.models.PollResult:
        return ghark.models.PollResult(
            _snapshot(), "next", watch.cursors.review, (), ()
        )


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
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = pathlib.Path(directory.name)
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

        sibling_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(sibling_tmp.cleanup)
        sibling = pathlib.Path(sibling_tmp.name) / "sibling-wt"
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
        other_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(other_tmp.cleanup)
        other_repo = pathlib.Path(other_tmp.name)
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
        plain_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(plain_tmp.cleanup)
        non_git = pathlib.Path(plain_tmp.name)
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

        other_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(other_tmp.cleanup)
        other_repo = pathlib.Path(other_tmp.name)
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
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        github = await _mock_client(_discovery_responder(self.AUTHORED))
        self.addAsyncCleanup(github.close)
        state = ghark.session.SessionState()

        with self.assertLogs("ghark", "WARNING") as logs:
            await ghark.server.SessionService(state, github).discover(
                pathlib.Path(directory.name)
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


class SessionStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state_dir = pathlib.Path(directory.name)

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


class SessionPersistenceServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state_dir = pathlib.Path(directory.name)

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
        polled = anyio.Event()

        class CatchUpGitHub(_SingleObservationGitHub):
            async def observation(
                self, watch: ghark.models.WatchState
            ) -> ghark.models.PollResult:
                seen_cursors.append(watch.cursors.timeline)
                polled.set()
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
            unittest.mock.patch("ghark.watcher.raise_flag"),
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
                    await polled.wait()
                # Wait a beat so poller.poll() finishes recording events.
                while not state.pending_triggers():
                    await anyio.sleep(0.005)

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
        global_dir = tempfile.TemporaryDirectory()
        self.addCleanup(global_dir.cleanup)
        cursor0 = datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC)
        cursor1 = datetime.datetime(2026, 1, 1, 0, 5, tzinfo=datetime.UTC)
        pr = ghark.models.PullRequestRef("owner", "repo", 1)
        saved_watch = ghark.models.WatchState.initial(pr, _snapshot(), "c0", cursor0)
        ghark.store.save_session(
            self.state_dir, "s-iso", (saved_watch,), frozenset({"reviewer"})
        )

        polled = anyio.Event()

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
                polled.set()
                return ghark.models.PollResult(_snapshot(), "c1", cursor1, entries, ())

        state = ghark.session.SessionState()
        with unittest.mock.patch.dict(os.environ, {"XDG_STATE_HOME": global_dir.name}):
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
                    await polled.wait()
                while not flag_in_state_dir.exists():
                    await anyio.sleep(0.005)

            self.assertTrue(flag_in_state_dir.exists())
            self.assertFalse(
                (pathlib.Path(global_dir.name) / "ghark" / "s-iso.pending").exists()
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
        repo_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(repo_tmp.cleanup)
        repo = pathlib.Path(repo_tmp.name)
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
        log_dir = tempfile.TemporaryDirectory()
        self.addCleanup(log_dir.cleanup)
        log_file = pathlib.Path(log_dir.name) / "ghark.log"
        # Discovery runs in a directory that is not a checkout: it must fail
        # quietly, before any GitHub request, and leave the tools serving.
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "ghark"],
            env=os.environ
            | {
                "GH_TOKEN": "test-token",
                "GHARK_LOG_FILE": str(log_file),
                "CLAUDE_PROJECT_DIR": log_dir.name,
                "CLAUDE_CODE_SESSION_ID": "s1",
                "XDG_STATE_HOME": log_dir.name,
            },
            cwd=str(pathlib.Path.cwd()),
        )
        stale = pathlib.Path(log_dir.name) / "ghark" / "s1.pending"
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
        self.assertIn(f"Discovery skipped in {log_dir.name}", log)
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


FIXTURES = pathlib.Path(__file__).parent / "fixtures"


def _fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


async def _mock_client(
    respond: Callable[[httpx.Request], httpx.Response],
) -> ghark.gh.client.GitHubClient:
    client = ghark.gh.client.GitHubClient("test-token")
    await client._client.aclose()
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(respond),
        base_url="https://api.github.com",
    )
    return client


def _git(directory: pathlib.Path, *args: str) -> None:
    identity = ["-c", "user.name=Test", "-c", "user.email=test@example.com"]
    subprocess.run(["git", "-C", str(directory), *identity, *args], check=True)


def _discovery_responder(
    authored: list[tuple[str, str, int, str]], requests: list[str] | None = None
) -> Callable[[httpx.Request], httpx.Response]:
    """Answer the viewer, viewer-PR and baseline queries."""

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        query = json.loads(request.read())["query"]
        if "ViewerPullRequests" in query:
            name = "ViewerPullRequests"
            nodes = [
                {
                    "number": number,
                    "headRefName": branch,
                    "repository": {"name": repo, "owner": {"login": owner}},
                }
                for owner, repo, number, branch in authored
            ]
            page = {"nodes": nodes, "pageInfo": {"hasNextPage": False}}
            data: dict[str, Any] = {"viewer": {"pullRequests": page}}
        elif "PullRequestBatch" in query:
            name = "PullRequestBatch"
            pr_record = _pr_payload(
                timeline_items={
                    "nodes": [],
                    "pageInfo": {"hasNextPage": False, "endCursor": "cursor-1"},
                }
            )
            data = {"pr0": {"pullRequest": pr_record}}
        elif "PullRequest" in query:
            name = "PullRequest"
            pr_record = _pr_payload(
                timeline_items={
                    "nodes": [],
                    "pageInfo": {"hasNextPage": False, "endCursor": "cursor-1"},
                }
            )
            data = {"repository": {"pullRequest": pr_record}}
        else:
            name = "viewer"
            data = {"viewer": {"login": "Me"}}
        if requests is not None:
            requests.append(name)
        return httpx.Response(200, json={"data": data})

    return respond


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

        # Signed approval never triggers APPROVED even when opted in.
        signed_only = ghark.models.ActivityEvent.from_timeline(
            pr,
            next_snap,
            ghark.models.ReviewDetail(
                actor="reviewer",
                state=ghark.models.ReviewState.APPROVED,
                body=f"Looks good\n\n{ghark.models.CLAUDE_SIGNATURE}",
            ),
        ).for_reviewers(frozenset({"reviewer"}), frozenset({wt.APPROVED}))
        self.assertEqual(signed_only.wake_triggers, frozenset())

    def test_comment_edited_opt_in_deduplication_and_persistence(self) -> None:
        wt = ghark.models.WakeTrigger
        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        t0 = datetime.datetime(2026, 1, 1, 12, 0, 0, tzinfo=datetime.UTC)
        t1 = t0 + datetime.timedelta(seconds=10)
        t2 = t0 + datetime.timedelta(seconds=20)
        t3 = t0 + datetime.timedelta(seconds=30)
        t_pre = t0 - datetime.timedelta(seconds=60)

        comment_new = ghark.models.ThreadCommentDetail(
            comment_id=10,
            body="Initial note",
            actor="reviewer",
            created_at=t1,
            updated_at=t1,
        )
        comment_edited_once = dataclasses.replace(
            comment_new, body="Edited note", updated_at=t2
        )
        comment_edited_twice = dataclasses.replace(
            comment_new, body="Edited again", updated_at=t3
        )
        pre_sub_edited_before = ghark.models.ThreadCommentDetail(
            comment_id=5,
            body="Old edit",
            actor="reviewer",
            created_at=t_pre,
            updated_at=t0 - datetime.timedelta(seconds=1),
        )
        pre_sub_edited_after = ghark.models.ThreadCommentDetail(
            comment_id=6,
            body="Pre-sub edited after sub",
            actor="reviewer",
            created_at=t_pre,
            updated_at=t2,
        )
        stranger_edit = ghark.models.ThreadCommentDetail(
            comment_id=7,
            body="Untrusted edit",
            actor="stranger",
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
            ghark.models.ThreadCommentDetail(
                comment_id=1,
                body="naive",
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
        pre_sub_old = ghark.models.ThreadCommentDetail(
            comment_id=1,
            body="old edit",
            actor="reviewer",
            created_at=t_pre,
            updated_at=t0 - datetime.timedelta(seconds=1),
        )
        # Pending review comment submitted at t1: emitted once as THREAD_COMMENT,
        # not re-emitted on overlap.
        pending_comment = ghark.models.ThreadCommentDetail(
            comment_id=2,
            body="pending draft",
            actor="reviewer",
            review_id=500,
            created_at=t_pre,
            updated_at=t1,
        )
        # Unedited comment (updated_at == created_at).
        unedited = ghark.models.ThreadCommentDetail(
            comment_id=3,
            body="plain",
            actor="reviewer",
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
        signed_edit = ghark.models.ThreadCommentDetail(
            comment_id=4,
            body=f"Agent edit\n\n{ghark.models.CLAUDE_SIGNATURE}",
            actor="reviewer",
            created_at=t_pre,
            updated_at=t2,
        )
        edit_offset = dataclasses.replace(
            unedited, body="edit 1", updated_at=t2.astimezone(plus2)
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
        edit_utc = dataclasses.replace(unedited, body="edit 1", updated_at=t2)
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
        edit_newer = dataclasses.replace(unedited, body="edit 2", updated_at=t3)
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

        # Re-subscribing with different casing or different overrides is idempotent.
        again = await service.dispatch(
            "subscribe",
            {
                "pr": "OWNER/REPO#12",
                "wake_on": "none",
                "reviewers": ["someone-else"],
            },
        )
        assert isinstance(again, dict)
        self.assertEqual(again["status"], "already_subscribed")
        self.assertIs(state.watch(pr), watch_before)

        # Explicit empty reviewers=[] overrides session default to no reviewers.
        empty_rev = await service.dispatch(
            "subscribe", {"pr": "owner/repo#13", "reviewers": []}
        )
        assert isinstance(empty_rev, dict)
        self.assertEqual(empty_rev["reviewers"], [])
        watch13 = state.watch(ghark.models.PullRequestRef("owner", "repo", 13))
        assert watch13 is not None
        self.assertEqual(watch13.policy.reviewers, frozenset())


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
        created = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        updated = created + datetime.timedelta(minutes=5)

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
                    created_at=created,
                ).bounded(),
            ),
            ghark.models.ActivityEvent(
                pr,
                snap,
                ghark.models.ThreadCommentDetail(
                    comment_id=11,
                    actor="reviewer",
                    body=f"Edited inline.\n\n{marker}",
                    created_at=created,
                    updated_at=updated,
                    edited=True,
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


class StatusAndPollNowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state_dir = pathlib.Path(directory.name)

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

        first_failed = anyio.Event()
        third_poll = anyio.Event()
        poll_times: list[float] = []
        fail = True

        class RecoveringGitHub(_SingleObservationGitHub):
            async def observation(
                self, watch: ghark.models.WatchState
            ) -> ghark.models.PollResult:
                poll_times.append(anyio.current_time())
                if fail:
                    first_failed.set()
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

        with self.assertLogs("ghark", "WARNING"), anyio.fail_after(2):
            async with anyio.create_task_group() as tg:
                tg.start_soon(poller.run)
                await first_failed.wait()
                while poller.backoff.consecutive_failures == 0:
                    await anyio.sleep(0.005)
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


def _event(
    kind: str,
    body: str = "",
    actor: str = "",
    *,
    review_state: str | ghark.models.ReviewState = ghark.models.ReviewState.REVIEWED,
) -> ghark.models.ActivityEvent:
    pr = ghark.models.PullRequestRef("owner", "repo", 12)
    snapshot = _snapshot()
    activity_kind = ghark.models.ActivityKind[kind]
    if activity_kind is ghark.models.ActivityKind.COMMENT:
        event = ghark.models.ActivityEvent.from_timeline(
            pr, snapshot, ghark.models.CommentDetail(actor=actor, body=body)
        )
    elif activity_kind is ghark.models.ActivityKind.REVIEW:
        state = (
            review_state
            if isinstance(review_state, ghark.models.ReviewState)
            else ghark.models.ReviewState(review_state)
        )
        event = ghark.models.ActivityEvent.from_timeline(
            pr,
            snapshot,
            ghark.models.ReviewDetail(actor=actor, state=state, body=body),
        )
    elif activity_kind is ghark.models.ActivityKind.THREAD_COMMENT:
        event = ghark.models.ActivityEvent(
            pr,
            snapshot,
            ghark.models.ThreadCommentDetail(
                comment_id=1,
                body=body,
                actor=actor,
                created_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
            ).bounded(),
        )
    elif activity_kind is ghark.models.ActivityKind.CHECKS:
        event = ghark.models.ActivityEvent(
            pr,
            snapshot,
            ghark.models.ChecksDetail(
                ghark.models.CheckState.SUCCESS, ghark.models.CheckState.FAILURE
            ),
        )
    elif activity_kind is ghark.models.ActivityKind.MERGEABILITY:
        event = ghark.models.ActivityEvent(
            pr,
            snapshot,
            ghark.models.MergeabilityDetail(
                ghark.models.Mergeability.CONFLICTING, ghark.models.MergeState.DIRTY
            ),
        )
    elif activity_kind is ghark.models.ActivityKind.COMMIT:
        event = ghark.models.ActivityEvent(
            pr, snapshot, ghark.models.CommitDetail(headline=body, actor=actor)
        )
    else:
        event = ghark.models.ActivityEvent(
            pr, snapshot, ghark.models.LifecycleDetail(activity_kind, actor=actor)
        )
    return event.for_reviewers(ReviewerRequestTests.REVIEWERS)


def _snapshot() -> ghark.models.PullRequestSnapshot:
    return ghark.models.PullRequestSnapshot(
        status=ghark.models.PullRequestStatus.OPEN,
        mergeable=ghark.models.Mergeability.MERGEABLE,
        merge_state=ghark.models.MergeState.CLEAN,
        head_oid="abc123",
        checks=ghark.models.CheckState.SUCCESS,
        title="Example change",
        url="https://github.com/owner/repo/pull/12",
    )


def _pr_payload(
    *, timeline_items: dict[str, object], updated_at: str | None = None
) -> dict[str, object]:
    payload: dict[str, object] = {
        "url": "https://github.com/owner/repo/pull/12",
        "title": "Example change",
        "state": "OPEN",
        "merged": False,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "headRefOid": "abc123",
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]},
        "timelineItems": timeline_items,
        "reviews": {"nodes": []},
    }
    if updated_at is not None:
        payload["updatedAt"] = updated_at
    return payload
