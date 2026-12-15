"""Async GitHub GraphQL and REST client."""

from __future__ import annotations

import dataclasses
import datetime
import email.utils
import logging
import math
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, TypeGuard

import httpx
from graphql_query import Operation

from ..config import package_version
from ..models import (
    AuthoredPullRequest,
    Baseline,
    CheckFailure,
    CheckState,
    PollResult,
    PullRequestRef,
    PullRequestSnapshot,
    ReviewComment,
    TimelineDetail,
    WatchState,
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
    gql_parse_errors,
    gql_parse_failed_checks,
    gql_parse_pull_request,
    gql_parse_timeline,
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
    _client: httpx.AsyncClient = dataclasses.field(init=False, repr=False)
    _comment_etags: dict[tuple[PullRequestRef, str], str] = dataclasses.field(
        default_factory=dict, init=False, repr=False
    )

    def __post_init__(self) -> None:
        self._client = httpx.AsyncClient(
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": f"ghark/{package_version()}",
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

    async def baseline(self, pr: PullRequestRef) -> Baseline:
        """Read the initial snapshot and timeline cursor for a subscription."""
        data, review_cursor = await self._graphql_with_time(
            gql_baseline(), _pr_vars(pr)
        )
        record = _require_pr_record(data, pr)
        return Baseline(
            snapshot=record.to_snapshot(),
            timeline_cursor=record.timeline_page.end_cursor,
            review_cursor=review_cursor,
            pending_review_ids=record.pending_review_ids,
            updated_at=record.updated_at,
        )

    async def observation(self, watch: WatchState) -> PollResult:
        """Read new timeline activity and review comments since the last poll."""
        variables = _pr_vars(watch.pr) | {"after": watch.timeline_cursor}
        data, server_now = await self._graphql_with_time(gql_activity(), variables)
        record = _require_pr_record(data, watch.pr)
        return await self._finish_observation(watch, record, server_now)

    async def observations(
        self, watches: Sequence[WatchState]
    ) -> dict[PullRequestRef, PollResult | Exception]:
        """Read new activity across watches using aliased GraphQL batches."""
        if not watches:
            return {}
        if len(watches) == 1:
            return await self._observe_single(watches[0])

        results: dict[PullRequestRef, PollResult | Exception] = {}
        for start in range(0, len(watches), _BATCH_QUERY_SIZE):
            chunk = watches[start : start + _BATCH_QUERY_SIZE]
            abort_error = await self._observe_chunk(chunk, results)
            if abort_error is not None:
                for watch in watches[start + _BATCH_QUERY_SIZE :]:
                    results[watch.pr] = abort_error
                break
        return results

    async def _observe_single(
        self, watch: WatchState
    ) -> dict[PullRequestRef, PollResult | Exception]:
        try:
            return {watch.pr: await self.observation(watch)}
        except Exception as exc:
            return {watch.pr: exc}

    async def _observe_chunk(
        self,
        chunk: Sequence[WatchState],
        results: dict[PullRequestRef, PollResult | Exception],
    ) -> GitHubError | None:
        query, variables = gql_batch_activity(chunk, first=_BATCH_TIMELINE_PAGE_SIZE)
        try:
            response = await self._post_graphql(query, variables)
        except Exception as exc:
            _fill_results(chunk, results, exc)
            return exc if _is_abortable_chunk_error(exc) else None

        if response.has_rate_limit_error:
            rate_error = response.rate_limit_error()
            _fill_results(chunk, results, rate_error)
            return rate_error

        data = response.data or {}
        alias_errors, untargeted = _partition_batch_errors(response.errors, len(chunk))
        has_data = any(
            gql_parse_pull_request(data, alias=f"pr{i}") is not None
            for i in range(len(chunk))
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
        if untargeted:
            logger.warning(
                "Batch GraphQL poll returned untargeted errors (%s); "
                "falling back to per-PR polls",
                "; ".join(untargeted),
            )
        else:
            logger.warning(
                "Batch GraphQL poll returned no data; falling back to per-PR polls"
            )
        return await _run_chunk(chunk, results, lambda _, w: self.observation(w))

    async def _finish_chunk(
        self,
        chunk: Sequence[WatchState],
        data: dict[str, Any],
        alias_errors: dict[str, list[str]],
        untargeted: list[str],
        server_now: datetime.datetime,
        results: dict[PullRequestRef, PollResult | Exception],
    ) -> GitHubError | None:
        async def observe_one(index: int, watch: WatchState) -> PollResult:
            alias = f"pr{index}"
            if messages := alias_errors.get(alias):
                raise GitHubError("; ".join(messages))
            record = gql_parse_pull_request(data, alias=alias)
            if record is None:
                detail = "; ".join(untargeted) or f"Pull request not found: {watch.pr}"
                raise GitHubError(detail)
            return await self._finish_observation(watch, record, server_now)

        return await _run_chunk(chunk, results, observe_one)

    async def _finish_observation(
        self,
        watch: WatchState,
        initial_record: PullRequestPayload,
        server_now: datetime.datetime,
    ) -> PollResult:
        poll_started = max(watch.review_cursor, server_now)
        record, timeline, cursor = await self._collect_timeline(watch, initial_record)
        snapshot = record.to_snapshot()
        failed_checks = await self._maybe_failed_checks(watch, snapshot)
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
        )

    async def _collect_timeline(
        self, watch: WatchState, initial_record: PullRequestPayload
    ) -> tuple[PullRequestPayload, tuple[TimelineDetail, ...], str | None]:
        record = initial_record
        nodes: list[Any] = list(record.timeline_nodes)
        page = record.timeline_page
        cursor = watch.timeline_cursor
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
        return record, gql_parse_timeline(nodes, pr=watch.pr), page.end_cursor or cursor

    async def _maybe_failed_checks(
        self, watch: WatchState, snapshot: PullRequestSnapshot
    ) -> tuple[CheckFailure, ...]:
        entered_failure = snapshot.checks in {CheckState.FAILURE, CheckState.ERROR}
        changed = (
            watch.snapshot.checks != snapshot.checks
            or watch.snapshot.head_oid != snapshot.head_oid
        )
        if not (entered_failure and changed):
            return ()
        return await self._failed_checks_for(watch.pr)

    async def _failed_checks_for(self, pr: PullRequestRef) -> tuple[CheckFailure, ...]:
        try:
            data = await self._graphql(gql_failed_checks(), _pr_vars(pr))
            if gql_parse_pull_request(data) is None:
                raise GitHubError(f"Pull request not found: {pr}")
        except GitHubError as exc:
            if _is_abortable_limit_error(exc):
                raise
            logger.warning("Could not fetch failed checks for %s: %s", pr, exc)
            return ()
        return gql_parse_failed_checks(data)

    async def _maybe_review_comments(
        self,
        watch: WatchState,
        updated_at: str,
        timeline: tuple[TimelineDetail, ...],
        server_now: datetime.datetime,
        poll_started: datetime.datetime,
    ) -> tuple[tuple[ReviewComment, ...], datetime.datetime]:
        if _is_pr_idle(watch, updated_at, timeline, server_now):
            return (), watch.review_cursor
        since = watch.review_cursor - datetime.timedelta(seconds=1)
        page = await self._review_comment_records(watch.pr, since)
        if page.not_modified or (not page.records and page.etag_cached):
            return (), watch.review_cursor
        comments = (
            rest_parse_review_comments(page.records, pr=watch.pr)
            if page.records
            else ()
        )
        return comments, poll_started

    async def _graphql(
        self, query: Operation, variables: dict[str, Any]
    ) -> dict[str, Any]:
        data, _ = await self._graphql_with_time(query, variables)
        return data

    async def _graphql_with_time(
        self, query: Operation, variables: dict[str, Any]
    ) -> tuple[dict[str, Any], datetime.datetime]:
        response = await self._post_graphql(query, variables)
        if response.errors:
            if response.has_rate_limit_error:
                raise response.rate_limit_error()
            detail = "; ".join(error.message for error in response.errors)
            raise GitHubError(detail or "GraphQL error")
        if response.data is None:
            raise GitHubError("GitHub GraphQL response is missing data.")
        return response.data, response.server_now

    async def _post_graphql(
        self, query: Operation, variables: dict[str, Any]
    ) -> _GraphqlResponse:
        try:
            response = await self._client.post(
                _GRAPHQL_URL, json={"query": query.render(), "variables": variables}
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
        url = f"{_REST_URL}/repos/{pr.owner}/{pr.repo}/pulls/{pr.number}/comments"
        since_iso = _utc_iso(since)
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
                return _CommentPage(records=(), not_modified=True, etag_cached=True)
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
            return _CommentPage(
                records=tuple(comments), not_modified=False, etag_cached=False
            )
        if page1_etag:
            self._cache_comment_etag(cache_key, page1_etag)
            return _CommentPage(records=(), not_modified=False, etag_cached=True)
        self._comment_etags.pop(cache_key, None)
        return _CommentPage(records=(), not_modified=False, etag_cached=False)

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
    not_modified: bool
    etag_cached: bool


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
                _fill_results(chunk[i + 1 :], results, exc)
                return exc
    return None


def _fill_results(
    watches: Sequence[WatchState],
    results: dict[PullRequestRef, PollResult | Exception],
    error: Exception,
) -> None:
    for watch in watches:
        results[watch.pr] = error


def _require_pr_record(data: dict[str, Any], pr: PullRequestRef) -> PullRequestPayload:
    record = gql_parse_pull_request(data)
    if record is None:
        raise GitHubError(f"Pull request not found: {pr}")
    return record


def _pr_vars(pr: PullRequestRef) -> dict[str, str | int]:
    return {"owner": pr.owner, "name": pr.repo, "number": pr.number}


def _is_pr_idle(
    watch: WatchState,
    updated_at: str,
    timeline: tuple[TimelineDetail, ...],
    server_now: datetime.datetime,
) -> bool:
    if not watch.updated_at or updated_at != watch.updated_at or timeline:
        return False
    updated_dt = _parse_iso_utc(updated_at)
    return updated_dt is not None and (server_now - updated_dt) >= datetime.timedelta(
        seconds=1
    )


def _partition_batch_errors(
    errors: Sequence[GraphqlError], count: int
) -> tuple[dict[str, list[str]], list[str]]:
    aliases = {f"pr{i}" for i in range(count)}
    alias_errors: dict[str, list[str]] = {}
    untargeted: list[str] = []
    for error in errors:
        if error.path and isinstance(error.path[0], str) and error.path[0] in aliases:
            alias_errors.setdefault(error.path[0], []).append(error.message)
        else:
            untargeted.append(error.message)
    return alias_errors, untargeted


def _is_abortable_limit_error(exc: Exception) -> TypeGuard[GitHubError]:
    return isinstance(exc, GitHubError) and (
        exc.rate_limited or exc.retry_after is not None
    )


def _is_abortable_chunk_error(exc: Exception) -> TypeGuard[GitHubError]:
    return isinstance(exc, GitHubError) and (
        exc.rate_limited or exc.retry_after is not None or exc.transient
    )


def _to_utc(parsed: datetime.datetime) -> datetime.datetime:
    if parsed.utcoffset() is None:
        return parsed.replace(tzinfo=datetime.UTC)
    return parsed.astimezone(datetime.UTC)


def _utc_iso(dt: datetime.datetime) -> str:
    return (
        dt.astimezone(datetime.UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    )


def _parse_iso_utc(value: str) -> datetime.datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(datetime.UTC) if parsed.utcoffset() is not None else None


def _response_time(response: httpx.Response) -> datetime.datetime:
    """Server time from an HTTP ``Date`` header in UTC, else the local clock."""
    if date := response.headers.get("Date"):
        try:
            return _to_utc(email.utils.parsedate_to_datetime(date))
        except (TypeError, ValueError):
            pass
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


def _parse_retry_after_header(raw_retry: str, current: float) -> float | None:
    if not raw_retry:
        return None
    try:
        seconds = float(raw_retry)
    except ValueError:
        try:
            parsed = _to_utc(email.utils.parsedate_to_datetime(raw_retry))
        except (TypeError, ValueError):
            return None
        return max(0.0, parsed.timestamp() - current)
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _parse_rate_limit_reset(
    headers: httpx.Headers, current: float, *, force_reset: bool
) -> float | None:
    remaining = (headers.get("X-RateLimit-Remaining") or "").strip()
    if remaining != "0" and not force_reset:
        return None
    raw_reset = (headers.get("X-RateLimit-Reset") or "").strip()
    if not raw_reset:
        return None
    try:
        reset = float(raw_reset)
    except ValueError:
        return None
    if math.isfinite(reset) and reset >= 0:
        return max(0.0, reset - current) + 1.0
    return None


_GRAPHQL_URL = "https://api.github.com/graphql"
_REST_URL = "https://api.github.com"
_REVIEW_COMMENT_PAGE_SIZE = 100
_BATCH_QUERY_SIZE = 20
_BATCH_TIMELINE_PAGE_SIZE = 20
_MAX_ETAG_CACHE = 512
