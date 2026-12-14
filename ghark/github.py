"""GitHub API declarations, response projections, and client."""

import dataclasses
import datetime
import email.utils
import enum
import logging
import math
import os
import pathlib
import subprocess
from collections.abc import Sequence
from typing import Any, TypeVar

import anyio
import httpx
from graphql_query import Argument, Field, InlineFragment, Operation, Query, Variable

from .models import (
    ActivityKind,
    AuthoredPullRequest,
    Baseline,
    CheckFailure,
    CheckState,
    Mergeability,
    MergeState,
    PollResult,
    PullRequestRef,
    PullRequestSnapshot,
    PullRequestStatus,
    ReviewComment,
    TimelineEntry,
    WatchState,
)

__all__ = [
    "GitHubClient",
    "GitHubError",
    "git",
    "git_branch",
    "git_common_dir",
    "git_remote_urls",
    "github_token",
]

logger = logging.getLogger("ghark")


class GitHubError(RuntimeError):
    """A GitHub API request failed or returned invalid data."""

    def __init__(
        self,
        message: str,
        *,
        retry_after: float | None = None,
        transient: bool = False,
        rate_limited: bool = False,
    ) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.transient = transient
        self.rate_limited = rate_limited


def github_token() -> str:
    """Read the GitHub token from the standard environment variables, or else from
    the ``gh`` CLI's login."""
    if token := os.environ.get("GH_TOKEN"):
        return token
    if token := os.environ.get("GITHUB_TOKEN"):
        return token
    if token := gh_auth_token():
        return token
    raise GitHubError("Set GH_TOKEN or GITHUB_TOKEN, or log in with gh auth login.")


@dataclasses.dataclass(slots=True)
class GitHubClient:
    """Own the HTTP client and read GitHub pull request activity."""

    token: str = dataclasses.field(repr=False)
    _client: httpx.AsyncClient = dataclasses.field(init=False, repr=False)
    _comment_etags: dict[tuple[PullRequestRef, str], str] = dataclasses.field(
        default_factory=dict, init=False, repr=False
    )

    def __post_init__(self) -> None:
        self._client = httpx.AsyncClient(
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "ghark/0.1",
            },
            timeout=httpx.Timeout(20),
        )

    async def close(self) -> None:
        """Close the owned HTTP client."""
        await self._client.aclose()

    async def viewer_login(self) -> str:
        """Read the login of the token's owner."""
        data = await self._graphql(_VIEWER_LOGIN_QUERY, {})
        return data["viewer"]["login"]

    async def viewer_pull_requests(self) -> tuple[AuthoredPullRequest, ...]:
        """Read every open pull request authored by the token's owner."""
        authored: list[AuthoredPullRequest] = []
        variables: dict[str, Any] = {"after": None}
        while True:
            data = await self._graphql(_VIEWER_PULL_REQUESTS_QUERY, variables)
            connection = data["viewer"]["pullRequests"]
            authored.extend(
                _authored_pull_request(node) for node in connection["nodes"] if node
            )
            page_info = _dict(connection, "pageInfo")
            if not page_info.get("hasNextPage"):
                return tuple(authored)
            next_cursor = _str(page_info, "endCursor") or None
            if next_cursor is None or next_cursor == variables["after"]:
                raise GitHubError("GitHub pagination cursor did not advance.")
            variables["after"] = next_cursor

    async def baseline(self, pr: PullRequestRef) -> Baseline:
        """Read the initial snapshot and timeline cursor for a subscription."""
        data, review_cursor = await self._graphql_with_time(
            _BASELINE_QUERY, _graphql_variables(pr)
        )
        record = _pr_from_data(data, pr)
        page_info = _dict(_dict(record, "timelineItems"), "pageInfo")
        return Baseline(
            snapshot=_snapshot(record),
            timeline_cursor=_str(page_info, "endCursor") or None,
            review_cursor=review_cursor,
            pending_review_ids=frozenset(
                review_id
                for node in _dict_nodes(record, "reviews")
                if (review_id := _parse_int(node.get("fullDatabaseId"))) is not None
            ),
            updated_at=_str(record, "updatedAt"),
        )

    async def observation(self, watch: WatchState) -> PollResult:
        """Read new timeline activity and review comments since the last poll."""
        variables = _graphql_variables(watch.pr) | {"after": watch.timeline_cursor}
        data, server_now = await self._graphql_with_time(_ACTIVITY_QUERY, variables)
        record = _pr_from_data(data, watch.pr)
        return await self._finish_observation(watch, record, server_now)

    async def observations(
        self, watches: Sequence[WatchState]
    ) -> dict[PullRequestRef, PollResult | Exception]:
        """Read new activity across watches using aliased GraphQL batches."""
        if not watches:
            return {}
        if len(watches) == 1:
            watch = watches[0]
            try:
                return {watch.pr: await self.observation(watch)}
            except Exception as exc:
                return {watch.pr: exc}

        results: dict[PullRequestRef, PollResult | Exception] = {}
        for start in range(0, len(watches), _BATCH_QUERY_SIZE):
            chunk = watches[start : start + _BATCH_QUERY_SIZE]
            abort_error = await self._observe_chunk(chunk, results)
            if abort_error is not None:
                for watch in watches[start + _BATCH_QUERY_SIZE :]:
                    results[watch.pr] = abort_error
                break
        return results

    async def _observe_chunk(
        self,
        chunk: Sequence[WatchState],
        results: dict[PullRequestRef, PollResult | Exception],
    ) -> GitHubError | None:
        query, variables = _batch_activity_query(chunk)
        try:
            data, errors, server_now, rate_limit_retry = await self._graphql_batch(
                query, variables
            )
        except Exception as exc:
            for watch in chunk:
                results[watch.pr] = exc
            if isinstance(exc, GitHubError) and (
                exc.rate_limited or exc.retry_after is not None or exc.transient
            ):
                return exc
            return None

        if _has_rate_limit_error(errors):
            detail = "; ".join(
                _str(error, "message", "GraphQL error") for error in errors
            )
            rate_error = GitHubError(
                detail or "GraphQL rate limit exceeded",
                retry_after=rate_limit_retry,
                transient=True,
                rate_limited=True,
            )
            for watch in chunk:
                results[watch.pr] = rate_error
            return rate_error

        aliases = {f"pr{i}" for i in range(len(chunk))}
        alias_errors: dict[str, list[str]] = {}
        untargeted_errors: list[str] = []
        for error in errors:
            message = _str(error, "message", "GraphQL error")
            path = error.get("path")
            if (
                isinstance(path, list)
                and path
                and isinstance(path[0], str)
                and path[0] in aliases
            ):
                alias_errors.setdefault(path[0], []).append(message)
            else:
                untargeted_errors.append(message)

        has_usable_data = any(
            bool(_dict(_dict(data, f"pr{i}"), "pullRequest")) for i in range(len(chunk))
        )
        if not data or (untargeted_errors and not has_usable_data):
            if untargeted_errors:
                logger.warning(
                    "Batch GraphQL poll returned untargeted errors (%s); "
                    "falling back to per-PR polls",
                    "; ".join(untargeted_errors),
                )
            else:
                logger.warning(
                    "Batch GraphQL poll returned no data; falling back to per-PR polls"
                )
            for i, watch in enumerate(chunk):
                try:
                    results[watch.pr] = await self.observation(watch)
                except Exception as exc:
                    results[watch.pr] = exc
                    if isinstance(exc, GitHubError) and (
                        exc.rate_limited or exc.retry_after is not None
                    ):
                        for remaining_watch in chunk[i + 1 :]:
                            results[remaining_watch.pr] = exc
                        return exc
            return None

        if untargeted_errors:
            logger.warning(
                "Batch GraphQL poll returned untargeted errors with partial data: %s",
                "; ".join(untargeted_errors),
            )

        for i, watch in enumerate(chunk):
            alias = f"pr{i}"
            if messages := alias_errors.get(alias):
                results[watch.pr] = GitHubError("; ".join(messages))
                continue
            record = _dict(_dict(data, alias), "pullRequest")
            if not record:
                if untargeted_errors:
                    results[watch.pr] = GitHubError("; ".join(untargeted_errors))
                else:
                    results[watch.pr] = GitHubError(
                        f"Pull request not found: {watch.pr}"
                    )
                continue
            try:
                results[watch.pr] = await self._finish_observation(
                    watch, record, server_now
                )
            except Exception as exc:
                results[watch.pr] = exc
                if isinstance(exc, GitHubError) and (
                    exc.rate_limited or exc.retry_after is not None
                ):
                    for remaining_watch in chunk[i + 1 :]:
                        results[remaining_watch.pr] = exc
                    return exc
        return None

    async def _finish_observation(
        self,
        watch: WatchState,
        record: dict[str, Any],
        server_now: datetime.datetime,
    ) -> PollResult:
        poll_started = max(watch.review_cursor, server_now)
        connection = _dict(record, "timelineItems")
        nodes: list[Any] = list(connection.get("nodes") or ())
        page_info = _dict(connection, "pageInfo")
        cursor = watch.timeline_cursor
        next_cursor = _str(page_info, "endCursor") or None

        if page_info.get("hasNextPage"):
            variables: dict[str, Any] = _graphql_variables(watch.pr)
            while page_info.get("hasNextPage"):
                if next_cursor is None or next_cursor == cursor:
                    raise GitHubError(
                        "GitHub timeline pagination cursor did not advance."
                    )
                cursor = next_cursor
                variables["after"] = cursor
                data = await self._graphql(_ACTIVITY_QUERY, variables)
                record = _pr_from_data(data, watch.pr)
                connection = _dict(record, "timelineItems")
                nodes.extend(connection.get("nodes") or ())
                page_info = _dict(connection, "pageInfo")
                next_cursor = _str(page_info, "endCursor") or None

        cursor = next_cursor or cursor

        snapshot = _snapshot(record)
        updated_at = _str(record, "updatedAt")
        timeline_entries = _timeline_entries(nodes, pr=watch.pr)
        failed_checks: tuple[CheckFailure, ...] = ()
        if snapshot.checks in {CheckState.FAILURE, CheckState.ERROR} and (
            watch.snapshot.checks != snapshot.checks
            or watch.snapshot.head_oid != snapshot.head_oid
        ):
            failed_checks = await self._failed_checks_for(watch.pr)

        updated_at_dt = _parse_iso_utc(updated_at)
        idle = (
            bool(watch.updated_at)
            and updated_at == watch.updated_at
            and not timeline_entries
            and updated_at_dt is not None
            and (server_now - updated_at_dt) >= datetime.timedelta(seconds=1)
        )
        if idle:
            comments: tuple[ReviewComment, ...] = ()
            review_cursor = watch.review_cursor
        else:
            records, not_modified, etag_cached = await self._review_comment_records(
                watch.pr,
                watch.review_cursor - datetime.timedelta(seconds=1),
            )
            if not_modified or (not records and etag_cached):
                comments = ()
                review_cursor = watch.review_cursor
            else:
                comments = _review_comments(records, pr=watch.pr) if records else ()
                review_cursor = poll_started

        return PollResult(
            snapshot=snapshot,
            timeline_cursor=cursor,
            review_cursor=review_cursor,
            timeline_entries=timeline_entries,
            review_comments=comments,
            failed_checks=failed_checks,
            updated_at=updated_at,
        )

    async def _failed_checks_for(self, pr: PullRequestRef) -> tuple[CheckFailure, ...]:
        """Fetch failing check runs and status contexts for the latest commit."""
        try:
            data = await self._graphql(_FAILED_CHECKS_QUERY, _graphql_variables(pr))
            record = _pr_from_data(data, pr)
        except GitHubError as exc:
            if exc.rate_limited or exc.retry_after is not None:
                raise
            logger.warning("Could not fetch failed checks for %s: %s", pr, exc)
            return ()
        return _failed_checks(_latest_rollup(record))

    async def _graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        data, _ = await self._graphql_with_time(query, variables)
        return data

    async def _post_graphql(
        self, query: str, variables: dict[str, Any]
    ) -> tuple[dict[str, Any], datetime.datetime, float | None]:
        try:
            response = await self._client.post(
                _GRAPHQL_URL,
                json={"query": query, "variables": variables},
            )
            response.raise_for_status()
            result = response.json()
        except httpx.HTTPError as exc:
            raise _http_error(exc, "GitHub request failed") from exc
        except ValueError as exc:
            raise GitHubError(f"GitHub request failed: {exc}") from exc
        if not isinstance(result, dict):
            raise GitHubError("GitHub returned an invalid GraphQL response.")
        server_now = _response_time(response)
        rate_limit_retry: float | None = None
        if raw_errors := result.get("errors"):
            error_list = raw_errors if isinstance(raw_errors, list) else [raw_errors]
            if _has_rate_limit_error(error_list):
                rate_limit_retry = _retry_after_seconds(
                    response, now=server_now.timestamp(), force_reset=True
                )
        return result, server_now, rate_limit_retry

    async def _graphql_with_time(
        self, query: str, variables: dict[str, Any]
    ) -> tuple[dict[str, Any], datetime.datetime]:
        result, server_now, rate_limit_retry = await self._post_graphql(
            query, variables
        )
        if errors := result.get("errors"):
            error_list = errors if isinstance(errors, list) else [errors]
            detail = "; ".join(
                _str(error, "message", "GraphQL error")
                for error in error_list
                if isinstance(error, dict)
            )
            if _has_rate_limit_error(error_list):
                raise GitHubError(
                    detail or "GraphQL rate limit exceeded",
                    retry_after=rate_limit_retry,
                    transient=True,
                    rate_limited=True,
                )
            raise GitHubError(detail or "GraphQL error")
        data = result.get("data")
        if not isinstance(data, dict):
            raise GitHubError("GitHub GraphQL response is missing data.")
        return data, server_now

    async def _graphql_batch(
        self, query: str, variables: dict[str, Any]
    ) -> tuple[dict[str, Any], list[dict[str, Any]], datetime.datetime, float | None]:
        result, server_now, rate_limit_retry = await self._post_graphql(
            query, variables
        )
        raw_data = result.get("data")
        data = raw_data if isinstance(raw_data, dict) else {}
        raw_errors = result.get("errors")
        if isinstance(raw_errors, list):
            errors = [
                error if isinstance(error, dict) else {"message": "GraphQL error"}
                for error in raw_errors
            ]
        elif raw_errors:
            errors = [{"message": "GraphQL error"}]
        else:
            errors = []
        return data, errors, server_now, rate_limit_retry

    def _cache_comment_etag(self, key: tuple[PullRequestRef, str], etag: str) -> None:
        self._comment_etags.pop(key, None)
        self._comment_etags[key] = etag
        while len(self._comment_etags) > _MAX_ETAG_CACHE:
            self._comment_etags.pop(next(iter(self._comment_etags)))

    def _evict_comment_etags(self, pr: PullRequestRef) -> None:
        for key in [k for k in self._comment_etags if k[0] == pr]:
            del self._comment_etags[key]

    async def _review_comment_records(
        self,
        pr: PullRequestRef,
        since: datetime.datetime,
    ) -> tuple[list[dict[str, Any]], bool, bool]:
        """Read all review-thread comments newer than the supplied cursor."""
        url = f"{_REST_URL}/repos/{pr.owner}/{pr.repo}/pulls/{pr.number}/comments"
        since_iso = (
            since.astimezone(datetime.UTC)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )
        cache_key = (pr, since_iso)
        etag = self._comment_etags.get(cache_key)
        params = {
            "since": since_iso,
            "per_page": _REVIEW_COMMENT_PAGE_SIZE,
        }
        comments: list[dict[str, Any]] = []
        page1_etag: str | None = None
        page = 1
        try:
            while True:
                headers = {"If-None-Match": etag} if page == 1 and etag else None
                response = await self._client.get(
                    url, params=params | {"page": page}, headers=headers
                )
                if page == 1 and response.status_code == 304:
                    if refreshed := response.headers.get("ETag"):
                        self._cache_comment_etag(cache_key, refreshed)
                    return [], True, True
                response.raise_for_status()
                if page == 1:
                    page1_etag = response.headers.get("ETag") or None
                records = response.json()
                if not isinstance(records, list):
                    raise GitHubError("GitHub returned an invalid review comment list.")
                comments.extend(records)
                if len(records) < _REVIEW_COMMENT_PAGE_SIZE:
                    if comments:
                        self._evict_comment_etags(pr)
                        return comments, False, False
                    if page1_etag:
                        self._cache_comment_etag(cache_key, page1_etag)
                        return [], False, True
                    self._comment_etags.pop(cache_key, None)
                    return [], False, False
                page += 1
        except httpx.HTTPError as exc:
            raise _http_error(exc, "GitHub review comment request failed") from exc
        except ValueError as exc:
            raise GitHubError(f"GitHub review comment request failed: {exc}") from exc


def gh(*args: str) -> str:
    # stdin is the MCP transport; the child must not inherit it.
    try:
        result = subprocess.run(
            ["gh", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_GH_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def gh_auth_token() -> str:
    return gh("auth", "token")


async def git(directory: pathlib.Path, *args: str) -> str:
    """Run git in ``directory`` and return its stdout; raise if git fails."""
    # stdin is the MCP transport; the child must not inherit it.
    with anyio.fail_after(_GIT_TIMEOUT_SECONDS):
        result = await anyio.run_process(
            ["git", "-C", str(directory), *args],
            stdin=subprocess.DEVNULL,
            check=False,
        )
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip()
        raise RuntimeError(f"git {args[0]} failed in {directory}: {detail}")
    return result.stdout.decode(errors="replace")


async def git_remote_urls(directory: pathlib.Path) -> tuple[str, ...]:
    """The fetch and push URLs of every remote, each once, in git's order."""
    lines = (await git(directory, "remote", "-v")).splitlines()
    return tuple(dict.fromkeys(line.split()[1] for line in lines if line.strip()))


async def git_branch(directory: pathlib.Path) -> str:
    """The checked-out branch; empty when HEAD is detached."""
    return (await git(directory, "branch", "--show-current")).strip()


async def git_common_dir(directory: pathlib.Path) -> pathlib.Path:
    """The shared ``.git`` directory of a checkout or linked worktree."""
    output = (await git(directory, "rev-parse", "--git-common-dir")).strip()
    if not output:
        raise RuntimeError(f"git rev-parse returned empty common dir in {directory}")
    raw = pathlib.Path(output)
    return (raw if raw.is_absolute() else directory / raw).resolve()


_GH_TIMEOUT_SECONDS = 10
_GIT_TIMEOUT_SECONDS = 10
_GRAPHQL_URL = "https://api.github.com/graphql"
_REST_URL = "https://api.github.com"
_REVIEW_COMMENT_PAGE_SIZE = 100
_BATCH_QUERY_SIZE = 20
_BATCH_TIMELINE_PAGE_SIZE = 20
_MAX_ETAG_CACHE = 512


def _enum_list(*values: str) -> str:
    """Format GraphQL enum literals as an unquoted list argument value."""
    return "[" + ", ".join(values) + "]"


def _latest_commit_rollup_field(fields: list[str | Field]) -> Field:
    return Field(
        name="commits",
        arguments=[Argument(name="last", value=1)],
        fields=[
            Field(
                name="nodes",
                fields=[
                    Field(
                        name="commit",
                        fields=[Field(name="statusCheckRollup", fields=fields)],
                    )
                ],
            )
        ],
    )


def _pull_request_query(
    *,
    owner: Variable,
    name: Variable,
    number: Variable,
    fields: Sequence[str | Field | InlineFragment],
    alias: str | None = None,
) -> Query:
    return Query(
        name="repository",
        alias=alias,
        arguments=[
            Argument(name="owner", value=owner),
            Argument(name="name", value=name),
        ],
        fields=[
            Field(
                name="pullRequest",
                arguments=[Argument(name="number", value=number)],
                fields=list(fields),
            )
        ],
    )


_OWNER_VAR = Variable(name="owner", type="String!")
_NAME_VAR = Variable(name="name", type="String!")
_NUMBER_VAR = Variable(name="number", type="Int!")
_AFTER_VAR = Variable(name="after", type="String")
_PR_VARIABLES = [_OWNER_VAR, _NAME_VAR, _NUMBER_VAR]

_PULL_REQUEST_FIELDS: tuple[str | Field, ...] = (
    "url",
    "title",
    "state",
    "merged",
    "mergeable",
    "mergeStateStatus",
    "headRefOid",
    "updatedAt",
    _latest_commit_rollup_field(["state"]),
)

_TIMELINE_ITEM_TYPES = (
    "PULL_REQUEST_COMMIT",
    "PULL_REQUEST_REVIEW",
    "ISSUE_COMMENT",
    "CLOSED_EVENT",
    "REOPENED_EVENT",
    "MERGED_EVENT",
)

_TIMELINE_NODE_FRAGMENTS: tuple[InlineFragment, ...] = (
    InlineFragment(
        type="PullRequestCommit",
        fields=[
            Field(
                name="commit",
                fields=["messageHeadline", Field(name="author", fields=["name"])],
            )
        ],
    ),
    InlineFragment(
        type="PullRequestReview",
        fields=[
            "fullDatabaseId",
            "state",
            "body",
            "url",
            Field(name="author", fields=["login"]),
        ],
    ),
    InlineFragment(
        type="IssueComment",
        fields=[
            "fullDatabaseId",
            "body",
            "url",
            Field(name="author", fields=["login"]),
        ],
    ),
    InlineFragment(
        type="ClosedEvent",
        fields=[Field(name="actor", fields=["login"])],
    ),
    InlineFragment(
        type="ReopenedEvent",
        fields=[Field(name="actor", fields=["login"])],
    ),
    InlineFragment(
        type="MergedEvent",
        fields=[Field(name="actor", fields=["login"])],
    ),
)


def _timeline_field(*, after_var: Variable, first: int = 100) -> Field:
    return Field(
        name="timelineItems",
        arguments=[
            Argument(name="first", value=first),
            Argument(name="after", value=after_var),
            Argument(name="itemTypes", value=_enum_list(*_TIMELINE_ITEM_TYPES)),
        ],
        fields=[
            Field(
                name="nodes",
                typename=True,
                fields=list(_TIMELINE_NODE_FRAGMENTS),
            ),
            Field(name="pageInfo", fields=["hasNextPage", "endCursor"]),
        ],
    )


_VIEWER_LOGIN_QUERY = Operation(
    type="query",
    queries=[Query(name="viewer", fields=["login"])],
).render()

_VIEWER_PULL_REQUESTS_QUERY = Operation(
    type="query",
    name="ViewerPullRequests",
    variables=[_AFTER_VAR],
    queries=[
        Query(
            name="viewer",
            fields=[
                Field(
                    name="pullRequests",
                    arguments=[
                        Argument(name="states", value="OPEN"),
                        Argument(name="first", value=100),
                        Argument(name="after", value=_AFTER_VAR),
                    ],
                    fields=[
                        Field(
                            name="nodes",
                            fields=[
                                "number",
                                "headRefName",
                                Field(
                                    name="repository",
                                    fields=[
                                        "name",
                                        Field(name="owner", fields=["login"]),
                                    ],
                                ),
                            ],
                        ),
                        Field(name="pageInfo", fields=["hasNextPage", "endCursor"]),
                    ],
                )
            ],
        )
    ],
).render()

_FAILED_CHECKS_QUERY = Operation(
    type="query",
    name="PullRequestFailedChecks",
    variables=_PR_VARIABLES,
    queries=[
        _pull_request_query(
            owner=_OWNER_VAR,
            name=_NAME_VAR,
            number=_NUMBER_VAR,
            fields=[
                _latest_commit_rollup_field(
                    [
                        Field(
                            name="contexts",
                            arguments=[Argument(name="last", value=100)],
                            fields=[
                                Field(
                                    name="nodes",
                                    typename=True,
                                    fields=[
                                        InlineFragment(
                                            type="CheckRun",
                                            fields=[
                                                "name",
                                                "conclusion",
                                                "detailsUrl",
                                            ],
                                        ),
                                        InlineFragment(
                                            type="StatusContext",
                                            fields=[
                                                "context",
                                                "state",
                                                "targetUrl",
                                            ],
                                        ),
                                    ],
                                )
                            ],
                        )
                    ]
                )
            ],
        )
    ],
).render()

_BASELINE_QUERY = Operation(
    type="query",
    name="PullRequest",
    variables=_PR_VARIABLES,
    queries=[
        _pull_request_query(
            owner=_OWNER_VAR,
            name=_NAME_VAR,
            number=_NUMBER_VAR,
            fields=[
                *_PULL_REQUEST_FIELDS,
                Field(
                    name="timelineItems",
                    arguments=[Argument(name="last", value=1)],
                    fields=[Field(name="pageInfo", fields=["endCursor"])],
                ),
                Field(
                    name="reviews",
                    arguments=[
                        Argument(name="states", value=_enum_list("PENDING")),
                        Argument(name="first", value=10),
                    ],
                    fields=[Field(name="nodes", fields=["fullDatabaseId"])],
                ),
            ],
        )
    ],
).render()

_ACTIVITY_QUERY = Operation(
    type="query",
    name="PullRequestEvents",
    variables=[*_PR_VARIABLES, _AFTER_VAR],
    queries=[
        _pull_request_query(
            owner=_OWNER_VAR,
            name=_NAME_VAR,
            number=_NUMBER_VAR,
            fields=[
                *_PULL_REQUEST_FIELDS,
                _timeline_field(after_var=_AFTER_VAR),
            ],
        )
    ],
).render()


def _batch_activity_query(
    watches: Sequence[WatchState],
) -> tuple[str, dict[str, Any]]:
    """Build one aliased GraphQL query covering page 1 for every watch."""
    var_defs: list[Variable] = []
    queries: list[Query] = []
    variables: dict[str, Any] = {}
    for i, watch in enumerate(watches):
        owner_var = Variable(name=f"owner{i}", type="String!")
        name_var = Variable(name=f"name{i}", type="String!")
        number_var = Variable(name=f"number{i}", type="Int!")
        after_var = Variable(name=f"after{i}", type="String")
        var_defs.extend((owner_var, name_var, number_var, after_var))
        queries.append(
            _pull_request_query(
                owner=owner_var,
                name=name_var,
                number=number_var,
                alias=f"pr{i}",
                fields=[
                    *_PULL_REQUEST_FIELDS,
                    _timeline_field(
                        after_var=after_var, first=_BATCH_TIMELINE_PAGE_SIZE
                    ),
                ],
            )
        )
        variables[owner_var.name] = watch.pr.owner
        variables[name_var.name] = watch.pr.repo
        variables[number_var.name] = watch.pr.number
        variables[after_var.name] = watch.timeline_cursor
    operation = Operation(
        type="query",
        name="PullRequestBatch",
        variables=var_defs,
        queries=queries,
    )
    return operation.render(), variables


EnumValue = TypeVar("EnumValue", bound=enum.StrEnum)


def _parse_iso_utc(value: str) -> datetime.datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.utcoffset() is None:
        return None
    return parsed.astimezone(datetime.UTC)


def _response_time(response: httpx.Response) -> datetime.datetime:
    """Server time from an HTTP ``Date`` header in UTC, else the local clock."""
    date = response.headers.get("Date")
    if date:
        try:
            parsed = email.utils.parsedate_to_datetime(date)
        except (TypeError, ValueError):
            pass
        else:
            if parsed.utcoffset() is None:
                return parsed.replace(tzinfo=datetime.UTC)
            return parsed.astimezone(datetime.UTC)
    return datetime.datetime.now(datetime.UTC)


def _retry_after_seconds(
    response: httpx.Response,
    *,
    now: float | None = None,
    force_reset: bool = False,
) -> float | None:
    """Return server-requested retry wait in seconds from rate-limit headers."""
    current = _response_time(response).timestamp() if now is None else now
    raw_retry = (response.headers.get("Retry-After") or "").strip()
    if raw_retry:
        try:
            seconds = float(raw_retry)
        except ValueError:
            try:
                parsed = email.utils.parsedate_to_datetime(raw_retry)
            except (TypeError, ValueError):
                parsed = None
            if parsed is not None:
                if parsed.utcoffset() is None:
                    parsed = parsed.replace(tzinfo=datetime.UTC)
                return max(0.0, parsed.timestamp() - current)
        else:
            if math.isfinite(seconds) and seconds >= 0:
                return seconds

    remaining = (response.headers.get("X-RateLimit-Remaining") or "").strip()
    if remaining == "0" or force_reset:
        raw_reset = (response.headers.get("X-RateLimit-Reset") or "").strip()
        if raw_reset:
            try:
                reset = float(raw_reset)
            except ValueError:
                return None
            if math.isfinite(reset) and reset >= 0:
                return max(0.0, reset - current) + 1.0
    return None


def _http_error(exc: httpx.HTTPError, prefix: str) -> GitHubError:
    """Translate an httpx error into a ``GitHubError`` with retry metadata."""
    if isinstance(exc, httpx.HTTPStatusError):
        response = exc.response
        if response.status_code in {403, 429, 503}:
            try:
                body_text = response.text
            except httpx.ResponseNotRead:
                body_text = ""
            remaining = (response.headers.get("X-RateLimit-Remaining") or "").strip()
            is_rate_limit = response.status_code == 429 or (
                response.status_code == 403
                and (remaining == "0" or "rate limit" in body_text.lower())
            )
            retry_after = _retry_after_seconds(response, force_reset=is_rate_limit)
            if response.status_code == 403 and retry_after is not None:
                is_rate_limit = True
        else:
            is_rate_limit = False
            retry_after = None
        transient = is_rate_limit or response.status_code in {500, 502, 503, 504}
        return GitHubError(
            f"{prefix}: {exc}",
            retry_after=retry_after,
            transient=transient,
            rate_limited=is_rate_limit,
        )
    if isinstance(exc, httpx.TransportError):
        return GitHubError(f"{prefix}: {exc}", transient=True)
    return GitHubError(f"{prefix}: {exc}")


def _has_rate_limit_error(errors: Sequence[Any]) -> bool:
    return any(
        isinstance(error, dict)
        and (
            error.get("type") == "RATE_LIMITED"
            or "rate limit" in _str(error, "message").lower()
        )
        for error in errors
    )


def _graphql_variables(pr: PullRequestRef) -> dict[str, str | int]:
    return {"owner": pr.owner, "name": pr.repo, "number": pr.number}


def _known(enum_type: type[EnumValue], value: Any, unknown: EnumValue) -> EnumValue:
    if not isinstance(value, str) or not value:
        return unknown
    try:
        return enum_type(value)
    except ValueError:
        return unknown


_FAILED_CHECK_CONCLUSIONS = frozenset(
    {"FAILURE", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "CANCELLED"}
)
_FAILED_STATUS_STATES = frozenset({"FAILURE", "ERROR"})


def _str(record: dict[str, Any], key: str, default: str = "") -> str:
    value = record.get(key)
    return value if isinstance(value, str) and value else default


def _dict(record: dict[str, Any], key: str) -> dict[str, Any]:
    value = record.get(key)
    return value if isinstance(value, dict) else {}


def _dict_nodes(record: dict[str, Any], key: str) -> list[dict[str, Any]]:
    nodes = _dict(record, key).get("nodes")
    if not isinstance(nodes, list):
        return []
    return [node for node in nodes if isinstance(node, dict)]


def _optional_int(value: Any) -> int | None:
    return value if type(value) is int else None


def _parse_int(value: Any) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def _latest_rollup(record: dict[str, Any]) -> dict[str, Any]:
    commits = _dict_nodes(record, "commits")
    if not commits:
        return {}
    return _dict(_dict(commits[-1], "commit"), "statusCheckRollup")


def _failed_checks(rollup: dict[str, Any]) -> tuple[CheckFailure, ...]:
    failures: list[CheckFailure] = []
    for node in _dict_nodes(rollup, "contexts"):
        match node.get("__typename"):
            case "CheckRun":
                conclusion = _str(node, "conclusion")
                if conclusion in _FAILED_CHECK_CONCLUSIONS:
                    failures.append(
                        CheckFailure(
                            name=_str(node, "name"),
                            conclusion=conclusion,
                            url=_str(node, "detailsUrl"),
                        )
                    )
            case "StatusContext":
                state = _str(node, "state")
                if state in _FAILED_STATUS_STATES:
                    failures.append(
                        CheckFailure(
                            name=_str(node, "context"),
                            conclusion=state,
                            url=_str(node, "targetUrl"),
                        )
                    )
    return tuple(failures)


def _snapshot(record: dict[str, Any]) -> PullRequestSnapshot:
    status = (
        PullRequestStatus.MERGED
        if record.get("merged")
        else _known(PullRequestStatus, record.get("state"), PullRequestStatus.UNKNOWN)
    )
    rollup = _latest_rollup(record)
    checks = _known(CheckState, rollup.get("state"), CheckState.UNKNOWN)
    return PullRequestSnapshot(
        status=status,
        mergeable=_known(Mergeability, record.get("mergeable"), Mergeability.UNKNOWN),
        merge_state=_known(
            MergeState, record.get("mergeStateStatus"), MergeState.UNKNOWN
        ),
        head_oid=_str(record, "headRefOid"),
        checks=checks,
        title=_str(record, "title", "(untitled)"),
        url=_str(record, "url"),
    )


def _timeline_entries(
    nodes: list[Any], *, pr: PullRequestRef | None = None
) -> tuple[TimelineEntry, ...]:
    """Project timeline nodes, skipping any this version cannot read.

    A node that cannot be read is logged and skipped rather than failing the
    poll; otherwise the cursor never advances and the PR fails on every poll.

    A pending review is skipped, and the cursor may pass it. GitHub orders a
    review by its submission time, so the submitted review appears again after
    the cursor.
    """
    entries: list[TimelineEntry] = []
    suffix = f" for {pr}" if pr is not None else ""
    for node in nodes:
        if not isinstance(node, dict):
            logger.warning(
                "Skipped unreadable GitHub timeline item%s: %r", suffix, node
            )
            continue
        if node.get("state") == "PENDING":
            continue  # The viewer's unsubmitted draft review.
        entry = _timeline_entry(node)
        if entry is None:
            logger.warning(
                "Skipped GitHub timeline item%s: %s", suffix, node.get("__typename")
            )
        else:
            entries.append(entry)
    return tuple(entries)


def _timeline_entry(node: dict[str, Any]) -> TimelineEntry | None:
    match node.get("__typename"):
        case "PullRequestCommit":
            commit = _dict(node, "commit")
            author = _dict(commit, "author")
            return TimelineEntry(
                ActivityKind.COMMIT,
                _str(commit, "messageHeadline", "New commit"),
                _str(author, "name"),
            )
        case "PullRequestReview":
            author = _dict(node, "author")
            return TimelineEntry(
                ActivityKind.REVIEW,
                actor=_str(author, "login"),
                body=_str(node, "body"),
                url=_str(node, "url"),
                review_state=_str(node, "state", "REVIEWED"),
                database_id=_parse_int(node.get("fullDatabaseId")),
            )
        case "IssueComment":
            author = _dict(node, "author")
            return TimelineEntry(
                ActivityKind.COMMENT,
                actor=_str(author, "login"),
                body=_str(node, "body"),
                url=_str(node, "url"),
                database_id=_parse_int(node.get("fullDatabaseId")),
            )
        case "ClosedEvent" | "ReopenedEvent" | "MergedEvent" as typename:
            kind, verb = {
                "ClosedEvent": (ActivityKind.CLOSED, "closed"),
                "ReopenedEvent": (ActivityKind.REOPENED, "reopened"),
                "MergedEvent": (ActivityKind.MERGED, "merged"),
            }[typename]
            return TimelineEntry(
                kind,
                f"Pull request {verb}",
                _str(_dict(node, "actor"), "login"),
            )
        case _:
            return None


def _review_comments(
    records: list[Any], *, pr: PullRequestRef | None = None
) -> tuple[ReviewComment, ...]:
    """Project REST review comments, skipping malformed records with a warning."""
    comments: list[ReviewComment] = []
    suffix = f" for {pr}" if pr is not None else ""
    for record in records:
        if not isinstance(record, dict):
            logger.warning(
                "Skipped unreadable GitHub review comment%s: %r", suffix, record
            )
            continue
        try:
            comments.append(_review_comment(record))
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            logger.warning("Skipped malformed GitHub review comment%s: %s", suffix, exc)
    return tuple(comments)


def _review_comment(record: dict[str, Any]) -> ReviewComment:
    line = _optional_int(record.get("line"))
    if line is None:
        line = _optional_int(record.get("original_line"))
    return ReviewComment(
        comment_id=record["id"],
        created_at=datetime.datetime.fromisoformat(
            record["created_at"].replace("Z", "+00:00")
        ),
        body=_str(record, "body"),
        actor=_str(_dict(record, "user"), "login"),
        review_id=_optional_int(record.get("pull_request_review_id")),
        path=_str(record, "path"),
        line=line,
        diff_hunk=_str(record, "diff_hunk"),
        in_reply_to_id=_optional_int(record.get("in_reply_to_id")),
        url=_str(record, "html_url"),
    )


def _pr_from_data(data: dict[str, Any], pr: PullRequestRef) -> dict[str, Any]:
    record = _dict(data, "repository").get("pullRequest")
    if not isinstance(record, dict):
        raise GitHubError(f"Pull request not found: {pr}")
    return record


def _authored_pull_request(node: dict[str, Any]) -> AuthoredPullRequest:
    repository = node["repository"]
    return AuthoredPullRequest(
        pr=PullRequestRef(
            repository["owner"]["login"], repository["name"], node["number"]
        ),
        head_branch=node["headRefName"],
    )
