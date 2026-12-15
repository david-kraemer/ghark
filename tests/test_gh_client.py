"""Tests for GraphQL queries, wire schema projections, and GitHubClient polling."""

import dataclasses
import datetime
import importlib.metadata
import json
import os
import subprocess
import sys
import unittest
import unittest.mock
from typing import Any

import anyio
import graphql
import graphql.language.ast as gql_ast
import httpx
from _helpers import (
    _fixture,
    _mock_client,
    _pr_payload,
    _QuietGitHub,
    _snapshot,
)
from pydantic import ValidationError

import ghark.channel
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
import ghark.watcher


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

    def test_parse_items_logs_validation_reason_for_known_typename(self) -> None:
        with self.assertLogs("ghark", "WARNING") as logs:
            parsed = ghark.gh.gql_parse_timeline(
                [
                    {"__typename": "CrossReferencedEvent"},
                    {"__typename": "PullRequestCommit", "commit": "not-a-dict"},
                ]
            )
        self.assertEqual(len(parsed), 1)  # PullRequestCommit tolerates bad commit
        self.assertTrue(
            any("CrossReferencedEvent" in line for line in logs.output), logs.output
        )

        # A failing known typename with a ValidationError preserves the reason.
        with self.assertLogs("ghark", "WARNING") as logs2:
            ghark.gh.schema._parse_items(
                ghark.gh.schema._AuthoredPullRequestNode.model_validate,
                [{"__typename": "PullRequest", "number": -1}],
                label="authored pull request",
            )
        self.assertTrue(
            any("PullRequest (" in line and "number" in line for line in logs2.output),
            logs2.output,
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

        (observed,) = ghark.gh.rest_parse_review_comments([record])
        comment = observed.comment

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
            timestamp=observed.created_at,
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
        (sanitized_obs,) = ghark.gh.rest_parse_review_comments([bad_types])
        sanitized = sanitized_obs.comment
        self.assertIsNone(sanitized.line)
        self.assertIsNone(sanitized.in_reply_to_id)
        self.assertEqual(sanitized.url, "")


_GITHUB_SUBSET_SCHEMA = graphql.build_schema(
    """
    scalar DateTime
    scalar GitObjectID
    scalar URI

    enum PullRequestState { OPEN CLOSED MERGED }
    enum MergeableState { MERGEABLE CONFLICTING UNKNOWN }
    enum MergeStateStatus {
      BEHIND BLOCKED CLEAN DIRTY DRAFT HAS_HOOKS UNKNOWN UNSTABLE
    }
    enum StatusState { ERROR EXPECTED FAILURE PENDING SUCCESS }
    enum PullRequestReviewState {
      PENDING COMMENTED APPROVED CHANGES_REQUESTED DISMISSED
    }
    enum CheckStatusState {
      QUEUED IN_PROGRESS COMPLETED WAITING PENDING REQUESTED
    }
    enum CheckConclusionState {
      ACTION_REQUIRED TIMED_OUT CANCELLED FAILURE SUCCESS
      NEUTRAL SKIPPED STARTUP_FAILURE STALE
    }
    enum PullRequestTimelineItemsItemType {
      PULL_REQUEST_COMMIT
      PULL_REQUEST_REVIEW
      ISSUE_COMMENT
      CLOSED_EVENT
      REOPENED_EVENT
      MERGED_EVENT
      REVIEW_REQUESTED_EVENT
      READY_FOR_REVIEW_EVENT
      LABELED_EVENT
    }

    type PageInfo {
      hasNextPage: Boolean!
      endCursor: String
    }

    interface Actor { login: String! }
    type User implements Actor {
      login: String!
      pullRequests(
        states: [PullRequestState!]
        first: Int
        after: String
      ): PullRequestConnection!
    }
    type Bot implements Actor { login: String! }
    type Mannequin implements Actor { login: String! }
    type Team { name: String! }
    union RequestedReviewer = User | Team | Bot | Mannequin

    type GitActor { name: String }
    type Label { name: String! }

    type CheckRun {
      name: String!
      status: CheckStatusState!
      conclusion: CheckConclusionState
      detailsUrl: URI
    }

    type StatusContext {
      context: String!
      state: StatusState!
      targetUrl: URI
    }

    union StatusCheckRollupContext = CheckRun | StatusContext
    type StatusCheckRollupContextConnection { nodes: [StatusCheckRollupContext] }

    type StatusCheckRollup {
      state: StatusState!
      contexts(first: Int, last: Int): StatusCheckRollupContextConnection!
    }

    type Commit {
      messageHeadline: String!
      committedDate: DateTime!
      author: GitActor
      statusCheckRollup: StatusCheckRollup
    }

    type PullRequestCommit { commit: Commit! }
    type PullRequestReview {
      fullDatabaseId: String
      state: PullRequestReviewState!
      body: String!
      url: URI!
      submittedAt: DateTime
      createdAt: DateTime!
      author: Actor
    }
    type IssueComment {
      fullDatabaseId: String
      body: String!
      url: URI!
      createdAt: DateTime!
      author: Actor
    }
    type ClosedEvent { createdAt: DateTime!, actor: Actor }
    type ReopenedEvent { createdAt: DateTime!, actor: Actor }
    type MergedEvent { createdAt: DateTime!, actor: Actor }
    type ReviewRequestedEvent {
      createdAt: DateTime!
      actor: Actor
      requestedReviewer: RequestedReviewer
    }
    type ReadyForReviewEvent { createdAt: DateTime!, actor: Actor }
    type LabeledEvent { createdAt: DateTime!, actor: Actor, label: Label! }

    union PullRequestTimelineItems =
      | PullRequestCommit
      | PullRequestReview
      | IssueComment
      | ClosedEvent
      | ReopenedEvent
      | MergedEvent
      | ReviewRequestedEvent
      | ReadyForReviewEvent
      | LabeledEvent

    type PullRequestTimelineItemsConnection {
      nodes: [PullRequestTimelineItems]
      pageInfo: PageInfo!
    }
    type PullRequestCommitConnection { nodes: [PullRequestCommit] }
    type PullRequestReviewConnection { nodes: [PullRequestReview] }

    type Repository {
      name: String!
      owner: Actor!
      pullRequest(number: Int!): PullRequest
    }

    type PullRequest {
      number: Int!
      headRefName: String!
      repository: Repository!
      url: URI!
      title: String!
      state: PullRequestState!
      merged: Boolean!
      mergeable: MergeableState!
      mergeStateStatus: MergeStateStatus!
      headRefOid: GitObjectID!
      updatedAt: DateTime!
      commits(first: Int, last: Int): PullRequestCommitConnection!
      timelineItems(
        first: Int
        last: Int
        after: String
        itemTypes: [PullRequestTimelineItemsItemType!]
      ): PullRequestTimelineItemsConnection!
      reviews(
        states: [PullRequestReviewState!]
        first: Int
        last: Int
      ): PullRequestReviewConnection!
    }

    type PullRequestConnection {
      nodes: [PullRequest]
      pageInfo: PageInfo!
    }

    type Query {
      viewer: User!
      repository(owner: String!, name: String!): Repository
    }
    """
)


class GraphQLQueryTests(unittest.TestCase):
    def _parse_and_validate(self, query: str) -> gql_ast.DocumentNode:
        document = graphql.parse(query)
        self.assertIsInstance(document, gql_ast.DocumentNode)
        errors = graphql.validate(_GITHUB_SUBSET_SCHEMA, document)
        self.assertEqual(errors, [], f"Validation errors: {errors}")
        return document

    def _operation(
        self, document: gql_ast.DocumentNode
    ) -> gql_ast.OperationDefinitionNode:
        ops = [
            defn
            for defn in document.definitions
            if isinstance(defn, gql_ast.OperationDefinitionNode)
        ]
        self.assertEqual(len(ops), 1)
        return ops[0]

    def _fragments(
        self, document: gql_ast.DocumentNode
    ) -> dict[str, gql_ast.FragmentDefinitionNode]:
        frags = [
            defn
            for defn in document.definitions
            if isinstance(defn, gql_ast.FragmentDefinitionNode)
        ]
        by_name = {frag.name.value: frag for frag in frags}
        self.assertEqual(len(by_name), len(frags))
        return by_name

    def _var_defs(self, op: gql_ast.OperationDefinitionNode) -> dict[str, str]:
        return {
            vd.variable.name.value: graphql.print_ast(vd.type)
            for vd in op.variable_definitions or ()
        }

    def _field(
        self,
        selection_set: gql_ast.SelectionSetNode | None,
        name: str,
        *,
        alias: str | None = None,
    ) -> gql_ast.FieldNode:
        assert selection_set is not None
        for sel in selection_set.selections:
            if not isinstance(sel, gql_ast.FieldNode):
                continue
            sel_alias = sel.alias.value if sel.alias is not None else None
            if sel.name.value == name and sel_alias == alias:
                return sel
        raise AssertionError(f"Field {name!r} (alias={alias!r}) not found")

    def _arg(self, field: gql_ast.FieldNode, name: str) -> gql_ast.ValueNode:
        for arg in field.arguments or ():
            if arg.name.value == name:
                return arg.value
        raise AssertionError(
            f"Argument {name!r} not found on field {field.name.value!r}"
        )

    def _field_names(
        self, selection_set: gql_ast.SelectionSetNode | None
    ) -> frozenset[str]:
        assert selection_set is not None
        return frozenset(
            sel.name.value
            for sel in selection_set.selections
            if isinstance(sel, gql_ast.FieldNode)
        )

    def _spread_names(
        self, selection_set: gql_ast.SelectionSetNode | None
    ) -> list[str]:
        assert selection_set is not None
        return [
            sel.name.value
            for sel in selection_set.selections
            if isinstance(sel, gql_ast.FragmentSpreadNode)
        ]

    def _inline_fragments(
        self, selection_set: gql_ast.SelectionSetNode | None
    ) -> dict[str, gql_ast.InlineFragmentNode]:
        assert selection_set is not None
        return {
            sel.type_condition.name.value: sel
            for sel in selection_set.selections
            if isinstance(sel, gql_ast.InlineFragmentNode)
            and sel.type_condition is not None
        }

    def _assert_enum_list(self, value: gql_ast.ValueNode, expected: list[str]) -> None:
        self.assertIsInstance(value, gql_ast.ListValueNode)
        assert isinstance(value, gql_ast.ListValueNode)
        for item in value.values:
            self.assertIsInstance(item, gql_ast.EnumValueNode)
        self.assertEqual(
            [
                item.value
                for item in value.values
                if isinstance(item, gql_ast.EnumValueNode)
            ],
            expected,
        )

    def _assert_pr_snapshot_fragment(
        self, fragment: gql_ast.FragmentDefinitionNode
    ) -> None:
        self.assertEqual(fragment.type_condition.name.value, "PullRequest")
        self.assertEqual(
            self._field_names(fragment.selection_set),
            frozenset(
                {
                    "url",
                    "title",
                    "state",
                    "merged",
                    "mergeable",
                    "mergeStateStatus",
                    "headRefOid",
                    "updatedAt",
                    "commits",
                }
            ),
        )
        commits = self._field(fragment.selection_set, "commits")
        last_arg = self._arg(commits, "last")
        self.assertIsInstance(last_arg, gql_ast.IntValueNode)
        assert isinstance(last_arg, gql_ast.IntValueNode)
        self.assertEqual(last_arg.value, "1")
        nodes = self._field(commits.selection_set, "nodes")
        commit = self._field(nodes.selection_set, "commit")
        rollup = self._field(commit.selection_set, "statusCheckRollup")
        self.assertEqual(self._field_names(rollup.selection_set), frozenset({"state"}))

    def _assert_timeline_item_fragment(
        self, fragment: gql_ast.FragmentDefinitionNode
    ) -> None:
        self.assertEqual(fragment.type_condition.name.value, "PullRequestTimelineItems")
        inlines = self._inline_fragments(fragment.selection_set)
        self.assertEqual(frozenset(inlines), ghark.gh.TIMELINE_TYPENAMES)

        commit = self._field(inlines["PullRequestCommit"].selection_set, "commit")
        self.assertEqual(
            self._field_names(commit.selection_set),
            frozenset({"messageHeadline", "committedDate", "author"}),
        )
        self.assertEqual(
            self._field_names(
                self._field(commit.selection_set, "author").selection_set
            ),
            frozenset({"name"}),
        )

        review = inlines["PullRequestReview"]
        self.assertEqual(
            self._field_names(review.selection_set),
            frozenset(
                {
                    "fullDatabaseId",
                    "state",
                    "body",
                    "url",
                    "submittedAt",
                    "createdAt",
                    "author",
                }
            ),
        )
        self.assertEqual(
            self._field_names(
                self._field(review.selection_set, "author").selection_set
            ),
            frozenset({"login"}),
        )

        comment = inlines["IssueComment"]
        self.assertEqual(
            self._field_names(comment.selection_set),
            frozenset({"fullDatabaseId", "body", "url", "createdAt", "author"}),
        )

        for event_name in (
            "ClosedEvent",
            "ReopenedEvent",
            "MergedEvent",
            "ReadyForReviewEvent",
        ):
            event_frag = inlines[event_name]
            self.assertEqual(
                self._field_names(event_frag.selection_set),
                frozenset({"createdAt", "actor"}),
            )
            self.assertEqual(
                self._field_names(
                    self._field(event_frag.selection_set, "actor").selection_set
                ),
                frozenset({"login"}),
            )

        rr = inlines["ReviewRequestedEvent"]
        self.assertEqual(
            self._field_names(rr.selection_set),
            frozenset({"createdAt", "actor", "requestedReviewer"}),
        )
        reviewer_inlines = self._inline_fragments(
            self._field(rr.selection_set, "requestedReviewer").selection_set
        )
        self.assertEqual(
            {
                name: self._field_names(frag.selection_set)
                for name, frag in reviewer_inlines.items()
            },
            {
                "User": frozenset({"login"}),
                "Team": frozenset({"name"}),
                "Bot": frozenset({"login"}),
                "Mannequin": frozenset({"login"}),
            },
        )

        labeled = inlines["LabeledEvent"]
        self.assertEqual(
            self._field_names(labeled.selection_set),
            frozenset({"createdAt", "actor", "label"}),
        )
        self.assertEqual(
            self._field_names(
                self._field(labeled.selection_set, "label").selection_set
            ),
            frozenset({"name"}),
        )

    def test_viewer_login_query_syntax(self) -> None:
        query = ghark.gh.gql.gql_viewer_login()
        doc = self._parse_and_validate(query)
        op = self._operation(doc)
        self.assertEqual(op.operation, gql_ast.OperationType.QUERY)
        assert op.name is not None
        self.assertEqual(op.name.value, "ViewerLogin")
        self.assertEqual(self._var_defs(op), {})
        viewer = self._field(op.selection_set, "viewer")
        self.assertEqual(self._field_names(viewer.selection_set), frozenset({"login"}))

    def test_viewer_pull_requests_query_syntax(self) -> None:
        query = ghark.gh.gql.gql_viewer_pull_requests()
        doc = self._parse_and_validate(query)
        op = self._operation(doc)
        assert op.name is not None
        self.assertEqual(op.name.value, "ViewerPullRequests")
        self.assertEqual(self._var_defs(op), {"after": "String"})
        viewer = self._field(op.selection_set, "viewer")
        prs = self._field(viewer.selection_set, "pullRequests")

        states = self._arg(prs, "states")
        self.assertIsInstance(states, gql_ast.EnumValueNode)
        assert isinstance(states, gql_ast.EnumValueNode)
        self.assertEqual(states.value, "OPEN")
        first = self._arg(prs, "first")
        self.assertIsInstance(first, gql_ast.IntValueNode)
        assert isinstance(first, gql_ast.IntValueNode)
        self.assertEqual(first.value, "100")
        after = self._arg(prs, "after")
        self.assertIsInstance(after, gql_ast.VariableNode)
        assert isinstance(after, gql_ast.VariableNode)
        self.assertEqual(after.name.value, "after")

        nodes = self._field(prs.selection_set, "nodes")
        self.assertEqual(
            self._field_names(nodes.selection_set),
            frozenset({"number", "headRefName", "repository"}),
        )
        repo = self._field(nodes.selection_set, "repository")
        self.assertEqual(
            self._field_names(repo.selection_set), frozenset({"name", "owner"})
        )
        self.assertEqual(
            self._field_names(self._field(repo.selection_set, "owner").selection_set),
            frozenset({"login"}),
        )
        page_info = self._field(prs.selection_set, "pageInfo")
        self.assertEqual(
            self._field_names(page_info.selection_set),
            frozenset({"hasNextPage", "endCursor"}),
        )

    def test_baseline_query_syntax(self) -> None:
        query = ghark.gh.gql.gql_baseline()
        doc = self._parse_and_validate(query)
        op = self._operation(doc)
        assert op.name is not None
        self.assertEqual(op.name.value, "PullRequest")
        self.assertEqual(
            self._var_defs(op),
            {"owner": "String!", "name": "String!", "number": "Int!"},
        )
        frags = self._fragments(doc)
        self.assertEqual(frozenset(frags), frozenset({"PullRequestSnapshot"}))
        self._assert_pr_snapshot_fragment(frags["PullRequestSnapshot"])

        repo = self._field(op.selection_set, "repository")
        pr = self._field(repo.selection_set, "pullRequest")
        self.assertEqual(self._spread_names(pr.selection_set), ["PullRequestSnapshot"])

        timeline = self._field(pr.selection_set, "timelineItems")
        last_arg = self._arg(timeline, "last")
        self.assertIsInstance(last_arg, gql_ast.IntValueNode)
        assert isinstance(last_arg, gql_ast.IntValueNode)
        self.assertEqual(last_arg.value, "1")
        self.assertEqual(
            self._field_names(
                self._field(timeline.selection_set, "pageInfo").selection_set
            ),
            frozenset({"endCursor"}),
        )

        reviews = self._field(pr.selection_set, "reviews")
        self._assert_enum_list(self._arg(reviews, "states"), ["PENDING"])
        first_arg = self._arg(reviews, "first")
        self.assertIsInstance(first_arg, gql_ast.IntValueNode)
        assert isinstance(first_arg, gql_ast.IntValueNode)
        self.assertEqual(first_arg.value, "10")
        self.assertEqual(
            self._field_names(
                self._field(reviews.selection_set, "nodes").selection_set
            ),
            frozenset({"fullDatabaseId"}),
        )

    def test_activity_query_syntax(self) -> None:
        query = ghark.gh.gql.gql_activity()
        doc = self._parse_and_validate(query)
        op = self._operation(doc)
        assert op.name is not None
        self.assertEqual(op.name.value, "PullRequestEvents")
        self.assertEqual(
            self._var_defs(op),
            {
                "owner": "String!",
                "name": "String!",
                "number": "Int!",
                "after": "String",
            },
        )
        frags = self._fragments(doc)
        self.assertEqual(
            frozenset(frags), frozenset({"PullRequestSnapshot", "TimelineItem"})
        )
        self._assert_pr_snapshot_fragment(frags["PullRequestSnapshot"])
        self._assert_timeline_item_fragment(frags["TimelineItem"])

        repo = self._field(op.selection_set, "repository")
        pr = self._field(repo.selection_set, "pullRequest")
        self.assertEqual(self._spread_names(pr.selection_set), ["PullRequestSnapshot"])

        timeline = self._field(pr.selection_set, "timelineItems")
        first_arg = self._arg(timeline, "first")
        self.assertIsInstance(first_arg, gql_ast.IntValueNode)
        assert isinstance(first_arg, gql_ast.IntValueNode)
        self.assertEqual(first_arg.value, "100")
        after_arg = self._arg(timeline, "after")
        self.assertIsInstance(after_arg, gql_ast.VariableNode)
        assert isinstance(after_arg, gql_ast.VariableNode)
        self.assertEqual(after_arg.name.value, "after")
        expected_item_types = [
            item_type for item_type, _ in ghark.gh.gql_timeline_specs()
        ]
        self._assert_enum_list(self._arg(timeline, "itemTypes"), expected_item_types)

        nodes = self._field(timeline.selection_set, "nodes")
        self.assertEqual(
            self._field_names(nodes.selection_set), frozenset({"__typename"})
        )
        self.assertEqual(self._spread_names(nodes.selection_set), ["TimelineItem"])
        page_info = self._field(timeline.selection_set, "pageInfo")
        self.assertEqual(
            self._field_names(page_info.selection_set),
            frozenset({"hasNextPage", "endCursor"}),
        )

    def test_failed_checks_query_syntax(self) -> None:
        query = ghark.gh.gql.gql_failed_checks()
        doc = self._parse_and_validate(query)
        op = self._operation(doc)
        assert op.name is not None
        self.assertEqual(op.name.value, "PullRequestFailedChecks")
        self.assertEqual(
            self._var_defs(op),
            {"owner": "String!", "name": "String!", "number": "Int!"},
        )
        repo = self._field(op.selection_set, "repository")
        pr = self._field(repo.selection_set, "pullRequest")
        commits = self._field(pr.selection_set, "commits")
        commit_nodes = self._field(commits.selection_set, "nodes")
        commit = self._field(commit_nodes.selection_set, "commit")
        rollup = self._field(commit.selection_set, "statusCheckRollup")
        contexts = self._field(rollup.selection_set, "contexts")
        last_arg = self._arg(contexts, "last")
        self.assertIsInstance(last_arg, gql_ast.IntValueNode)
        assert isinstance(last_arg, gql_ast.IntValueNode)
        self.assertEqual(last_arg.value, "100")

        nodes = self._field(contexts.selection_set, "nodes")
        self.assertEqual(
            self._field_names(nodes.selection_set), frozenset({"__typename"})
        )
        inlines = self._inline_fragments(nodes.selection_set)
        self.assertEqual(
            {
                name: self._field_names(frag.selection_set)
                for name, frag in inlines.items()
            },
            {
                "CheckRun": frozenset({"name", "status", "conclusion", "detailsUrl"}),
                "StatusContext": frozenset({"context", "state", "targetUrl"}),
            },
        )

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
        query, variables = ghark.gh.gql.gql_batch_activity(watches)
        doc = self._parse_and_validate(query)
        op = self._operation(doc)
        assert op.name is not None
        self.assertEqual(op.name.value, "PullRequestBatch")
        frags = self._fragments(doc)
        self.assertEqual(
            frozenset(frags), frozenset({"PullRequestSnapshot", "TimelineItem"})
        )
        self._assert_pr_snapshot_fragment(frags["PullRequestSnapshot"])
        self._assert_timeline_item_fragment(frags["TimelineItem"])

        expected_var_defs = {
            "owner0": "String!",
            "name0": "String!",
            "number0": "Int!",
            "after0": "String",
            "owner1": "String!",
            "name1": "String!",
            "number1": "Int!",
            "after1": "String",
        }
        var_defs = self._var_defs(op)
        self.assertEqual(var_defs, expected_var_defs)
        self.assertEqual(frozenset(var_defs), frozenset(variables))

        expected_item_types = [
            item_type for item_type, _ in ghark.gh.gql_timeline_specs()
        ]
        for idx in (0, 1):
            repo = self._field(op.selection_set, "repository", alias=f"pr{idx}")
            owner_arg = self._arg(repo, "owner")
            name_arg = self._arg(repo, "name")
            self.assertIsInstance(owner_arg, gql_ast.VariableNode)
            self.assertIsInstance(name_arg, gql_ast.VariableNode)
            assert isinstance(owner_arg, gql_ast.VariableNode)
            assert isinstance(name_arg, gql_ast.VariableNode)
            self.assertEqual(owner_arg.name.value, f"owner{idx}")
            self.assertEqual(name_arg.name.value, f"name{idx}")

            pr = self._field(repo.selection_set, "pullRequest")
            number_arg = self._arg(pr, "number")
            self.assertIsInstance(number_arg, gql_ast.VariableNode)
            assert isinstance(number_arg, gql_ast.VariableNode)
            self.assertEqual(number_arg.name.value, f"number{idx}")
            self.assertEqual(
                self._spread_names(pr.selection_set), ["PullRequestSnapshot"]
            )

            timeline = self._field(pr.selection_set, "timelineItems")
            first_arg = self._arg(timeline, "first")
            after_arg = self._arg(timeline, "after")
            self.assertIsInstance(first_arg, gql_ast.IntValueNode)
            self.assertIsInstance(after_arg, gql_ast.VariableNode)
            assert isinstance(first_arg, gql_ast.IntValueNode)
            assert isinstance(after_arg, gql_ast.VariableNode)
            self.assertEqual(first_arg.value, "20")
            self.assertEqual(after_arg.name.value, f"after{idx}")
            self._assert_enum_list(
                self._arg(timeline, "itemTypes"), expected_item_types
            )
            nodes = self._field(timeline.selection_set, "nodes")
            self.assertEqual(
                self._field_names(nodes.selection_set), frozenset({"__typename"})
            )
            self.assertEqual(self._spread_names(nodes.selection_set), ["TimelineItem"])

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
        query_first, variables = ghark.gh.gql.gql_batch_activity(watches)
        query_second, _ = ghark.gh.gql.gql_batch_activity(watches)

        doc = self._parse_and_validate(query_first)
        self.assertLess(len(query_first), 15_000)
        frags = self._fragments(doc)
        self.assertEqual(
            frozenset(frags), frozenset({"PullRequestSnapshot", "TimelineItem"})
        )
        self.assertEqual(
            frozenset(self._var_defs(self._operation(doc))), frozenset(variables)
        )
        self.assertEqual(query_first, query_second)

    def test_gql_and_schema_typename_parity(self) -> None:
        timeline_doc = graphql.parse(ghark.gh.gql_timeline_item())
        timeline_frags = self._fragments(timeline_doc)
        self.assertEqual(frozenset(timeline_frags), frozenset({"TimelineItem"}))
        timeline_inlines = self._inline_fragments(
            timeline_frags["TimelineItem"].selection_set
        )
        requested_timeline = frozenset(timeline_inlines)
        spec_timeline = frozenset(
            typename for _, typename in ghark.gh.gql_timeline_specs()
        )
        self.assertEqual(requested_timeline, spec_timeline)
        self.assertEqual(requested_timeline, ghark.gh.TIMELINE_TYPENAMES)

        reviewer_field = self._field(
            timeline_inlines["ReviewRequestedEvent"].selection_set, "requestedReviewer"
        )
        self.assertEqual(
            frozenset(self._inline_fragments(reviewer_field.selection_set)),
            frozenset({"User", "Team", "Bot", "Mannequin"}),
        )

        checks_doc = self._parse_and_validate(ghark.gh.gql_failed_checks())
        op = self._operation(checks_doc)
        repo = self._field(op.selection_set, "repository")
        pr = self._field(repo.selection_set, "pullRequest")
        commits = self._field(pr.selection_set, "commits")
        commit_nodes = self._field(commits.selection_set, "nodes")
        commit = self._field(commit_nodes.selection_set, "commit")
        rollup = self._field(commit.selection_set, "statusCheckRollup")
        contexts = self._field(rollup.selection_set, "contexts")
        context_nodes = self._field(contexts.selection_set, "nodes")
        requested_checks = frozenset(
            self._inline_fragments(context_nodes.selection_set)
        )
        self.assertEqual(requested_checks, ghark.gh.CHECK_CONTEXT_TYPENAMES)

    def test_git_and_config_import_isolation(self) -> None:
        checks = (
            (
                "ghark.git",
                "{'httpx', 'pydantic', 'graphql', 'mcp', 'typer', "
                "'ghark.cli', 'ghark.gh', 'ghark.gh.client', 'ghark.gh.schema', "
                "'ghark.gh.gql'}",
            ),
            (
                "ghark.config",
                "{'httpx', 'pydantic', 'graphql', 'mcp', 'typer', "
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
        self.assertEqual(comments[0].comment.comment_id, 10)
        self.assertEqual(comments[0].comment.line, 0)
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
        self.assertEqual(result.review_comments[0].comment.comment_id, 7)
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
            self.assertEqual(
                [c.comment.comment_id for c in poll4.review_comments], [77]
            )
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

        self.assertEqual([c.comment.comment_id for c in result.review_comments], [77])
        self.assertEqual(result.review_comments[0].comment.body, "Valid comment.")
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

        first_obs, second_obs = result.review_comments
        first_comment, second_comment = first_obs.comment, second_obs.comment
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
        base_keys = {
            "pr",
            "url",
            "title",
            "kind",
            "summary",
            "actor",
            "actionable",
            "wake_triggers",
            "timestamp",
        }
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
        (obs,) = result.review_comments
        comment = obs.comment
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

    async def test_graphql_transient_backend_errors_and_additional_failing_checks(
        self,
    ) -> None:
        # HTTP-200 GraphQL INTERNAL / timeout errors set transient=True;
        # NOT_FOUND does not.
        for payload, expected_transient in (
            ({"errors": [{"type": "INTERNAL", "message": "Backend hiccup"}]}, True),
            (
                {
                    "errors": [
                        {"message": "Something went wrong while executing your query."}
                    ]
                },
                True,
            ),
            (
                {"errors": [{"type": "NOT_FOUND", "message": "Could not resolve"}]},
                False,
            ),
        ):
            client = await _mock_client(
                lambda _, p=payload: httpx.Response(200, json=p)
            )
            try:
                with self.assertRaises(ghark.gh.GitHubError) as ctx:
                    await client.viewer_login()
                self.assertEqual(ctx.exception.transient, expected_transient)
            finally:
                await client.close()

        # Check #1 fails while check #2 is IN_PROGRESS -> next poll re-queries
        # and reports check #2.
        stage = {"step": 0}
        failed_queries = 0

        def respond(request: httpx.Request) -> httpx.Response:
            nonlocal failed_queries
            if request.url.path != "/graphql":
                return httpx.Response(200, json=[])
            query = json.loads(request.read())["query"]
            if "PullRequestFailedChecks" in query:
                failed_queries += 1
                if stage["step"] == 1:
                    nodes = [
                        {
                            "__typename": "CheckRun",
                            "name": "lint",
                            "status": "COMPLETED",
                            "conclusion": "FAILURE",
                            "detailsUrl": "https://example.test/lint",
                        },
                        {
                            "__typename": "CheckRun",
                            "name": "pytest",
                            "status": "IN_PROGRESS",
                            "conclusion": None,
                        },
                    ]
                else:
                    nodes = [
                        {
                            "__typename": "CheckRun",
                            "name": "lint",
                            "status": "COMPLETED",
                            "conclusion": "FAILURE",
                            "detailsUrl": "https://example.test/lint",
                        },
                        {
                            "__typename": "CheckRun",
                            "name": "pytest",
                            "status": "COMPLETED",
                            "conclusion": "FAILURE",
                            "detailsUrl": "https://example.test/pytest",
                        },
                    ]
                pr_data = {
                    "commits": {
                        "nodes": [
                            {
                                "commit": {
                                    "statusCheckRollup": {"contexts": {"nodes": nodes}}
                                }
                            }
                        ]
                    }
                }
                return httpx.Response(
                    200, json={"data": {"repository": {"pullRequest": pr_data}}}
                )
            pr_record = _pr_payload(
                timeline_items={
                    "nodes": [],
                    "pageInfo": {"hasNextPage": False, "endCursor": "c1"},
                }
            )
            state_str = "PENDING" if stage["step"] == 0 else "FAILURE"
            pr_record["commits"] = {
                "nodes": [{"commit": {"statusCheckRollup": {"state": state_str}}}]
            }
            return httpx.Response(
                200, json={"data": {"repository": {"pullRequest": pr_record}}}
            )

        pr = ghark.models.PullRequestRef("owner", "repo", 12)
        client = await _mock_client(respond)
        try:
            watch = await client.baseline(pr)
            stage["step"] = 1
            res1 = await client.observation(watch)
            self.assertTrue(res1.has_pending_checks)
            watch, events1 = watch.apply_poll(res1, frozenset())
            self.assertEqual(len(events1), 1)
            assert isinstance(events1[0].detail, ghark.models.ChecksDetail)
            self.assertEqual(
                [c.name for c in events1[0].detail.failed_checks], ["lint"]
            )
            self.assertTrue(watch.has_pending_checks)

            stage["step"] = 2
            res2 = await client.observation(watch)
            self.assertFalse(res2.has_pending_checks)
            watch, events2 = watch.apply_poll(res2, frozenset())
            self.assertEqual(len(events2), 1)
            assert isinstance(events2[0].detail, ghark.models.ChecksDetail)
            self.assertEqual(
                [c.name for c in events2[0].detail.failed_checks], ["pytest"]
            )
            self.assertFalse(watch.has_pending_checks)
            self.assertEqual(failed_queries, 2)

            # Once all checks completed, steady FAILURE does not re-query failed checks.
            res3 = await client.observation(watch)
            self.assertEqual(failed_queries, 2)
            self.assertEqual(res3.failed_checks, ())
        finally:
            await client.close()
