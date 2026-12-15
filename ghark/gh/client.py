"""Async GitHub GraphQL and REST client."""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import email.utils
import importlib.metadata
import itertools
import logging
import math
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, TypeGuard

import httpx

from ..models import (
    DEFAULT_GITHUB_HOST,
    AuthoredPullRequest,
    CheckFailure,
    CheckState,
    ObservedReviewComment,
    PollResult,
    PullRequestRef,
    PullRequestSnapshot,
    TimelineDetail,
    WatchState,
    format_utc_iso,
    parse_utc_iso,
    validate_github_host,
)
from .gql import (
    gql_activity,
    gql_baseline,
    gql_batch_activity,
    gql_failed_checks,
    gql_viewer_login,
    gql_viewer_pull_requests,
)
from .schema import (
    GraphqlError,
    PullRequestPayload,
    gql_has_pull_request,
    gql_parse_check_contexts,
    gql_parse_errors,
    gql_parse_pull_request,
    gql_parse_timeline_with_timestamps,
    gql_parse_viewer_login,
    gql_parse_viewer_pull_requests,
    rest_parse_review_comments,
)

__all__ = ["GitHubClient", "GitHubError"]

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


@dataclasses.dataclass(slots=True)
class GitHubClient:
    """Own the HTTP client and read GitHub pull request activity."""

    token: str = dataclasses.field(repr=False)
    host: str = DEFAULT_GITHUB_HOST
    _graphql_url: str = dataclasses.field(init=False, repr=False)
    _rest_url: str = dataclasses.field(init=False, repr=False)
    _client: httpx.AsyncClient = dataclasses.field(init=False, repr=False)
    _comment_etags: dict[tuple[PullRequestRef, str], str] = dataclasses.field(
        default_factory=dict, init=False, repr=False
    )

    def __post_init__(self) -> None:
        self.host = validate_github_host(self.host)
        self._graphql_url, self._rest_url = _api_urls(self.host)
        self._client = httpx.AsyncClient(
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": f"ghark/{_package_version()}",
            },
            timeout=httpx.Timeout(20),
        )

    async def close(self) -> None:
        """Close the owned HTTP client."""
        await self._client.aclose()

    async def viewer_login(self) -> str:
        """Read the login of the token's owner."""
        data = await self._graphql(gql_viewer_login(), {})
        try:
            return gql_parse_viewer_login(data)
        except ValueError as exc:
            raise GitHubError(
                f"GitHub viewer login response is invalid: {exc}"
            ) from exc

    async def viewer_pull_requests(self) -> tuple[AuthoredPullRequest, ...]:
        """Read every open pull request authored by the token's owner."""
        authored: list[AuthoredPullRequest] = []
        variables: dict[str, Any] = {"after": None}
        while True:
            data = await self._graphql(gql_viewer_pull_requests(), variables)
            try:
                page = gql_parse_viewer_pull_requests(data)
            except ValueError as exc:
                raise GitHubError(
                    f"GitHub viewer pull requests response is invalid: {exc}"
                ) from exc
            authored.extend(page.pull_requests)
            if not page.page_info.has_next_page:
                return tuple(authored)
            next_cursor = page.page_info.end_cursor
            if next_cursor is None or next_cursor == variables["after"]:
                raise GitHubError("GitHub pagination cursor did not advance.")
            variables["after"] = next_cursor

    async def baseline(self, pr: PullRequestRef) -> WatchState:
        """Read the initial snapshot and timeline cursor for a subscription."""
        data, review_cursor = await self._graphql_with_time(
            gql_baseline(), _pr_vars(pr)
        )
        record = _require_pr_record(data, pr)
        return WatchState.initial(
            pr,
            record.to_snapshot(),
            record.timeline_page.end_cursor,
            review_cursor,
            pending_review_ids=record.pending_review_ids,
            updated_at=record.updated_at,
        )

    async def observation(self, watch: WatchState) -> PollResult:
        """Read new timeline activity and review comments since the last poll."""
        variables = _pr_vars(watch.pr) | {"after": watch.cursors.timeline}
        data, server_now = await self._graphql_with_time(gql_activity(), variables)
        record = _require_pr_record(data, watch.pr)
        return await self._finish_observation(watch, record, server_now)

    async def observations(
        self, watches: Sequence[WatchState]
    ) -> dict[PullRequestRef, PollResult | Exception]:
        """Read new activity across watches using aliased GraphQL batches."""
        if not watches:
            return {}
        results: dict[PullRequestRef, PollResult | Exception] = {}
        if len(watches) == 1:
            await _run_chunk(watches, results, lambda _, w: self.observation(w))
            return results

        batches = itertools.batched(watches, _BATCH_QUERY_SIZE)
        for chunk in batches:
            abort_error = await self._observe_chunk(chunk, results)
            if abort_error is not None:
                results.update(
                    (w.pr, abort_error) for w in itertools.chain.from_iterable(batches)
                )
                break
        return results

    async def _observe_chunk(
        self,
        chunk: Sequence[WatchState],
        results: dict[PullRequestRef, PollResult | Exception],
    ) -> GitHubError | None:
        query, variables = gql_batch_activity(chunk, first=_BATCH_TIMELINE_PAGE_SIZE)
        try:
            response = await self._post_graphql(query, variables)
        except Exception as exc:
            results.update((w.pr, exc) for w in chunk)
            return exc if _is_retryable_error(exc) else None

        if response.has_rate_limit_error:
            rate_error = response.rate_limit_error()
            results.update((w.pr, rate_error) for w in chunk)
            return rate_error

        data = response.data or {}
        alias_errors, untargeted = _partition_batch_errors(response.errors, len(chunk))
        has_data = any(
            gql_has_pull_request(data, alias=f"pr{i}") for i in range(len(chunk))
        )
        if not data or (untargeted and not has_data):
            return await self._fallback_chunk(chunk, results, untargeted)

        if untargeted:
            logger.warning(
                "Batch GraphQL poll returned untargeted errors with partial data: %s",
                "; ".join(untargeted),
            )
        return await self._finish_chunk(
            chunk, data, alias_errors, untargeted, response.server_now, results
        )

    async def _fallback_chunk(
        self,
        chunk: Sequence[WatchState],
        results: dict[PullRequestRef, PollResult | Exception],
        untargeted: list[str],
    ) -> GitHubError | None:
        reason = (
            f"untargeted errors ({'; '.join(untargeted)})" if untargeted else "no data"
        )
        logger.warning(
            "Batch GraphQL poll returned %s; falling back to per-PR polls", reason
        )
        return await _run_chunk(chunk, results, lambda _, w: self.observation(w))

    async def _finish_chunk(
        self,
        chunk: Sequence[WatchState],
        data: dict[str, Any],
        alias_errors: dict[str, list[GraphqlError]],
        untargeted: list[str],
        server_now: datetime.datetime,
        results: dict[PullRequestRef, PollResult | Exception],
    ) -> GitHubError | None:
        async def observe_one(index: int, watch: WatchState) -> PollResult:
            alias = f"pr{index}"
            if errors := alias_errors.get(alias):
                detail = "; ".join(error.message for error in errors)
                raise GitHubError(
                    detail,
                    transient=any(error.is_transient for error in errors),
                )
            record = _require_pr_record(
                data,
                watch.pr,
                alias=alias,
                missing_detail="; ".join(untargeted),
            )
            return await self._finish_observation(watch, record, server_now)

        return await _run_chunk(chunk, results, observe_one)

    async def _finish_observation(
        self,
        watch: WatchState,
        initial_record: PullRequestPayload,
        server_now: datetime.datetime,
    ) -> PollResult:
        poll_started = max(watch.cursors.review, server_now)
        record, timeline, timestamps, cursor = await self._collect_timeline(
            watch, initial_record
        )
        snapshot = record.to_snapshot()
        failed_checks, has_pending_checks = await self._maybe_failed_checks(
            watch, snapshot
        )
        comments, review_cursor = await self._maybe_review_comments(
            watch, record.updated_at, timeline, server_now, poll_started
        )
        return PollResult(
            snapshot=snapshot,
            timeline_cursor=cursor,
            review_cursor=review_cursor,
            timeline_entries=timeline,
            review_comments=comments,
            failed_checks=failed_checks,
            updated_at=record.updated_at,
            has_pending_checks=has_pending_checks,
            timeline_timestamps=timestamps,
            polled_at=server_now,
        )

    async def _collect_timeline(
        self, watch: WatchState, initial_record: PullRequestPayload
    ) -> tuple[
        PullRequestPayload,
        tuple[TimelineDetail, ...],
        tuple[datetime.datetime | None, ...],
        str | None,
    ]:
        record = initial_record
        nodes: list[Any] = list(record.timeline_nodes)
        page = record.timeline_page
        cursor = watch.cursors.timeline
        variables = _pr_vars(watch.pr)
        while page.has_next_page:
            next_cursor = page.end_cursor
            if next_cursor is None or next_cursor == cursor:
                raise GitHubError("GitHub timeline pagination cursor did not advance.")
            cursor = next_cursor
            data = await self._graphql(gql_activity(), variables | {"after": cursor})
            record = _require_pr_record(data, watch.pr)
            nodes.extend(record.timeline_nodes)
            page = record.timeline_page
        timeline, timestamps = gql_parse_timeline_with_timestamps(nodes, pr=watch.pr)
        return record, timeline, timestamps, page.end_cursor or cursor

    async def _maybe_failed_checks(
        self, watch: WatchState, snapshot: PullRequestSnapshot
    ) -> tuple[tuple[CheckFailure, ...], bool]:
        entered_failure = snapshot.checks in {CheckState.FAILURE, CheckState.ERROR}
        changed = (
            watch.snapshot.checks != snapshot.checks
            or watch.snapshot.head_oid != snapshot.head_oid
        )
        if not (entered_failure and (changed or watch.has_pending_checks)):
            return (), False
        return await self._failed_checks_for(watch.pr)

    async def _failed_checks_for(
        self, pr: PullRequestRef
    ) -> tuple[tuple[CheckFailure, ...], bool]:
        try:
            data = await self._graphql(gql_failed_checks(), _pr_vars(pr))
            if not gql_has_pull_request(data):
                raise GitHubError(f"Pull request not found: {pr}")
            return gql_parse_check_contexts(data)
        except GitHubError as exc:
            if _is_retryable_error(exc):
                raise
            logger.warning("Could not fetch failed checks for %s: %s", pr, exc)
            return (), False
        except ValueError as exc:
            logger.warning("Could not parse failed checks for %s: %s", pr, exc)
            return (), False

    async def _maybe_review_comments(
        self,
        watch: WatchState,
        updated_at: str,
        timeline: tuple[TimelineDetail, ...],
        server_now: datetime.datetime,
        poll_started: datetime.datetime,
    ) -> tuple[tuple[ObservedReviewComment, ...], datetime.datetime]:
        if _is_pr_idle(watch, updated_at, timeline, server_now):
            return (), watch.cursors.review
        since = watch.cursors.review - datetime.timedelta(seconds=1)
        page = await self._review_comment_records(watch.pr, since)
        if page.keep_cursor:
            return (), watch.cursors.review
        comments = (
            rest_parse_review_comments(page.records, pr=watch.pr)
            if page.records
            else ()
        )
        return comments, poll_started

    async def _graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        data, _ = await self._graphql_with_time(query, variables)
        return data

    async def _graphql_with_time(
        self, query: str, variables: dict[str, Any]
    ) -> tuple[dict[str, Any], datetime.datetime]:
        response = await self._post_graphql(query, variables)
        if response.errors:
            if response.has_rate_limit_error:
                raise response.rate_limit_error()
            detail = "; ".join(error.message for error in response.errors)
            raise GitHubError(
                detail or "GraphQL error",
                transient=response.has_transient_error,
            )
        if response.data is None:
            raise GitHubError("GitHub GraphQL response is missing data.")
        return response.data, response.server_now

    async def _post_graphql(
        self, query: str, variables: dict[str, Any]
    ) -> _GraphqlResponse:
        try:
            response = await self._client.post(
                self._graphql_url,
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
        raw_data = result.get("data")
        errors = gql_parse_errors(result.get("errors"))
        retry = (
            _retry_after_seconds(response, now=server_now.timestamp(), force_reset=True)
            if any(error.is_rate_limited for error in errors)
            else None
        )
        return _GraphqlResponse(
            data=raw_data if isinstance(raw_data, dict) else None,
            errors=errors,
            server_now=server_now,
            rate_limit_retry=retry,
        )

    async def _review_comment_records(
        self, pr: PullRequestRef, since: datetime.datetime
    ) -> _CommentPage:
        """Read all review-thread comments newer than the supplied cursor."""
        url = f"{self._rest_url}/repos/{pr.owner}/{pr.repo}/pulls/{pr.number}/comments"
        since_iso = format_utc_iso(since, timespec="seconds")
        cache_key = (pr, since_iso)
        etag = self._comment_etags.get(cache_key)
        params = {"since": since_iso, "per_page": _REVIEW_COMMENT_PAGE_SIZE}
        try:
            return await self._fetch_comment_pages(pr, url, params, cache_key, etag)
        except httpx.HTTPError as exc:
            raise _http_error(exc, "GitHub review comment request failed") from exc
        except ValueError as exc:
            raise GitHubError(f"GitHub review comment request failed: {exc}") from exc

    async def _fetch_comment_pages(
        self,
        pr: PullRequestRef,
        url: str,
        params: dict[str, Any],
        cache_key: tuple[PullRequestRef, str],
        etag: str | None,
    ) -> _CommentPage:
        comments: list[Any] = []
        page1_etag: str | None = None
        page = 1
        while True:
            headers = {"If-None-Match": etag} if page == 1 and etag else None
            response = await self._client.get(
                url, params=params | {"page": page}, headers=headers
            )
            if page == 1 and response.status_code == 304:
                if refreshed := response.headers.get("ETag"):
                    self._cache_comment_etag(cache_key, refreshed)
                return _CommentPage((), keep_cursor=True)
            response.raise_for_status()
            if page == 1:
                page1_etag = response.headers.get("ETag") or None
            records = response.json()
            if not isinstance(records, list):
                raise GitHubError("GitHub returned an invalid review comment list.")
            comments.extend(records)
            if len(records) < _REVIEW_COMMENT_PAGE_SIZE:
                return self._finish_comment_records(pr, cache_key, comments, page1_etag)
            page += 1

    def _finish_comment_records(
        self,
        pr: PullRequestRef,
        cache_key: tuple[PullRequestRef, str],
        comments: list[Any],
        page1_etag: str | None,
    ) -> _CommentPage:
        if comments:
            for key in [k for k in self._comment_etags if k[0] == pr]:
                del self._comment_etags[key]
            return _CommentPage(tuple(comments))
        if page1_etag:
            self._cache_comment_etag(cache_key, page1_etag)
            return _CommentPage((), keep_cursor=True)
        self._comment_etags.pop(cache_key, None)
        return _CommentPage(())

    def _cache_comment_etag(self, key: tuple[PullRequestRef, str], etag: str) -> None:
        self._comment_etags.pop(key, None)
        self._comment_etags[key] = etag
        while len(self._comment_etags) > _MAX_ETAG_CACHE:
            self._comment_etags.pop(next(iter(self._comment_etags)))


# --- Internal records & HTTP helpers ------------------------------------------


@dataclasses.dataclass(frozen=True, slots=True)
class _GraphqlResponse:
    data: dict[str, Any] | None
    errors: tuple[GraphqlError, ...]
    server_now: datetime.datetime
    rate_limit_retry: float | None = None

    @property
    def has_rate_limit_error(self) -> bool:
        return any(error.is_rate_limited for error in self.errors)

    @property
    def has_transient_error(self) -> bool:
        return any(error.is_transient for error in self.errors)

    def rate_limit_error(self) -> GitHubError:
        detail = "; ".join(error.message for error in self.errors)
        return GitHubError(
            detail or "GraphQL rate limit exceeded",
            retry_after=self.rate_limit_retry,
            transient=True,
            rate_limited=True,
        )


@dataclasses.dataclass(frozen=True, slots=True)
class _CommentPage:
    records: tuple[Any, ...]
    keep_cursor: bool = False


async def _run_chunk(
    chunk: Sequence[WatchState],
    results: dict[PullRequestRef, PollResult | Exception],
    fetch_one: Callable[[int, WatchState], Awaitable[PollResult]],
) -> GitHubError | None:
    for i, watch in enumerate(chunk):
        try:
            results[watch.pr] = await fetch_one(i, watch)
        except Exception as exc:
            results[watch.pr] = exc
            if _is_abortable_limit_error(exc):
                results.update((w.pr, exc) for w in chunk[i + 1 :])
                return exc
    return None


def _require_pr_record(
    data: dict[str, Any],
    pr: PullRequestRef,
    *,
    alias: str = "repository",
    missing_detail: str = "",
) -> PullRequestPayload:
    try:
        record = gql_parse_pull_request(data, alias=alias)
    except ValueError as exc:
        raise GitHubError(
            f"GitHub pull request response is invalid for {pr}: {exc}"
        ) from exc
    if record is None:
        raise GitHubError(missing_detail or f"Pull request not found: {pr}")
    return record


def _pr_vars(pr: PullRequestRef) -> dict[str, str | int]:
    return {"owner": pr.owner, "name": pr.repo, "number": pr.number}


def _is_pr_idle(
    watch: WatchState,
    updated_at: str,
    timeline: tuple[TimelineDetail, ...],
    server_now: datetime.datetime,
) -> bool:
    if (
        not watch.cursors.updated_at
        or updated_at != watch.cursors.updated_at
        or timeline
    ):
        return False
    try:
        updated_dt = parse_utc_iso(updated_at)
    except ValueError:
        return False
    return (server_now - updated_dt) >= datetime.timedelta(seconds=1)


def _partition_batch_errors(
    errors: Sequence[GraphqlError], count: int
) -> tuple[dict[str, list[GraphqlError]], list[str]]:
    aliases = {f"pr{i}" for i in range(count)}
    alias_errors: dict[str, list[GraphqlError]] = {}
    untargeted: list[str] = []
    for error in errors:
        if error.path and isinstance(error.path[0], str) and error.path[0] in aliases:
            alias_errors.setdefault(error.path[0], []).append(error)
        else:
            untargeted.append(error.message)
    return alias_errors, untargeted


def _is_abortable_limit_error(exc: Exception) -> TypeGuard[GitHubError]:
    return isinstance(exc, GitHubError) and (
        exc.rate_limited or exc.retry_after is not None
    )


def _is_retryable_error(exc: Exception) -> TypeGuard[GitHubError]:
    return isinstance(exc, GitHubError) and (
        exc.rate_limited or exc.retry_after is not None or exc.transient
    )


def _to_utc(parsed: datetime.datetime) -> datetime.datetime:
    if parsed.utcoffset() is None:
        return parsed.replace(tzinfo=datetime.UTC)
    return parsed.astimezone(datetime.UTC)


def _response_time(response: httpx.Response) -> datetime.datetime:
    """Server time from an HTTP ``Date`` header in UTC, else the local clock."""
    if date := response.headers.get("Date"):
        with contextlib.suppress(TypeError, ValueError):
            return _to_utc(email.utils.parsedate_to_datetime(date))
    return datetime.datetime.now(datetime.UTC)


def _http_error(exc: httpx.HTTPError, prefix: str) -> GitHubError:
    """Translate an httpx error into a ``GitHubError`` with retry metadata."""
    if isinstance(exc, httpx.TransportError):
        return GitHubError(f"{prefix}: {exc}", transient=True)
    if not isinstance(exc, httpx.HTTPStatusError):
        return GitHubError(f"{prefix}: {exc}")

    response = exc.response
    status = response.status_code
    is_rate_limit, retry_after = _rate_limit_info(response)
    transient = is_rate_limit or status in {500, 502, 503, 504}
    return GitHubError(
        f"{prefix}: {exc}",
        retry_after=retry_after,
        transient=transient,
        rate_limited=is_rate_limit,
    )


def _rate_limit_info(response: httpx.Response) -> tuple[bool, float | None]:
    if response.status_code not in {403, 429, 503}:
        return False, None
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
    return is_rate_limit, retry_after


def _retry_after_seconds(
    response: httpx.Response,
    *,
    now: float | None = None,
    force_reset: bool = False,
) -> float | None:
    """Return server-requested retry wait in seconds from rate-limit headers."""
    current = _response_time(response).timestamp() if now is None else now
    raw_retry = (response.headers.get("Retry-After") or "").strip()
    if (retry := _parse_retry_after_header(raw_retry, current)) is not None:
        return retry
    return _parse_rate_limit_reset(response.headers, current, force_reset=force_reset)


def _parse_nonneg_float(raw: str) -> float | None:
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _parse_retry_after_header(raw_retry: str, current: float) -> float | None:
    if not raw_retry:
        return None
    if (seconds := _parse_nonneg_float(raw_retry)) is not None:
        return seconds
    try:
        parsed = _to_utc(email.utils.parsedate_to_datetime(raw_retry))
    except (TypeError, ValueError):
        return None
    return max(0.0, parsed.timestamp() - current)


def _parse_rate_limit_reset(
    headers: httpx.Headers, current: float, *, force_reset: bool
) -> float | None:
    remaining = (headers.get("X-RateLimit-Remaining") or "").strip()
    if remaining != "0" and not force_reset:
        return None
    raw_reset = (headers.get("X-RateLimit-Reset") or "").strip()
    reset = _parse_nonneg_float(raw_reset) if raw_reset else None
    return max(0.0, reset - current) + 1.0 if reset is not None else None


def _api_urls(host: str) -> tuple[str, str]:
    if host == DEFAULT_GITHUB_HOST:
        return _GRAPHQL_URL, _REST_URL
    return f"https://{host}/api/graphql", f"https://{host}/api/v3"


def _package_version() -> str:
    try:
        return importlib.metadata.version("ghark")
    except importlib.metadata.PackageNotFoundError:
        return "0.0.0"


_GRAPHQL_URL = "https://api.github.com/graphql"
_REST_URL = "https://api.github.com"
_REVIEW_COMMENT_PAGE_SIZE = 100
_BATCH_QUERY_SIZE = 20
_BATCH_TIMELINE_PAGE_SIZE = 20
_MAX_ETAG_CACHE = 512
