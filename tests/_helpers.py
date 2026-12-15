"""Shared fixtures, stubs, and payload builders for offline ghark tests."""

import datetime
import json
import pathlib
import subprocess
from collections.abc import Callable, Sequence
from typing import Any

import httpx

import ghark.gh
import ghark.gh.client
import ghark.models

FIXTURES = pathlib.Path(__file__).parent / "fixtures"
DEFAULT_REVIEWERS = frozenset({"reviewer"})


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
    return event.for_reviewers(DEFAULT_REVIEWERS)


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
