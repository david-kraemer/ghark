"""Pydantic v2 wire-response schemas for GitHub GraphQL and REST payloads."""

import contextlib
import datetime
import enum
import logging
from collections.abc import Callable, Mapping, Sequence
from typing import Annotated, Any, Literal, TypeAlias, TypeVar, get_args

from pydantic import (
    AliasPath,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    TypeAdapter,
    ValidationError,
    model_validator,
)

from ..models import (
    ActivityKind,
    AuthoredPullRequest,
    CheckFailure,
    CheckState,
    CommentDetail,
    CommitDetail,
    LabeledDetail,
    LifecycleDetail,
    Mergeability,
    MergeState,
    PullRequestRef,
    PullRequestSnapshot,
    PullRequestStatus,
    ReadyForReviewDetail,
    ReviewDetail,
    ReviewRequestedDetail,
    ReviewState,
    ThreadCommentDetail,
    TimelineDetail,
    coerce_enum,
    parse_utc_iso,
)

__all__ = [
    "CHECK_CONTEXT_TYPENAMES",
    "TIMELINE_TYPENAMES",
    "GraphqlError",
    "PageInfo",
    "PullRequestPayload",
    "ViewerPullRequestsPage",
    "gql_parse_errors",
    "gql_parse_failed_checks",
    "gql_parse_pull_request",
    "gql_parse_timeline",
    "gql_parse_viewer_login",
    "gql_parse_viewer_pull_requests",
    "rest_parse_review_comments",
    "tolerant_enum",
]

logger = logging.getLogger("ghark")

EnumT = TypeVar("EnumT", bound=enum.StrEnum)


# --- Public wire-boundary parsers (mirroring gh/gql.py) -----------------------


def gql_parse_viewer_login(data: Mapping[str, Any]) -> str:
    """Extract the viewer's login from a ``gql_viewer_login()`` response."""
    return _ViewerLogin.model_validate(data).login


def gql_parse_viewer_pull_requests(data: Mapping[str, Any]) -> "ViewerPullRequestsPage":
    """Extract one page of authored PRs from ``gql_viewer_pull_requests()``."""
    page = _ViewerPullRequests.model_validate(data)
    authored = _parse_items(
        _AuthoredPullRequestNode.model_validate,
        page.nodes,
        label="authored pull request",
        skip_none=True,
    )
    return ViewerPullRequestsPage(
        pull_requests=tuple(item.to_authored() for item in authored),
        page_info=page.page_info,
    )


def gql_parse_pull_request(
    data: Mapping[str, Any], *, alias: str = "repository"
) -> "PullRequestPayload | None":
    """Extract and validate ``data[alias].pullRequest``, or ``None`` if absent."""
    raw_pr = _raw_pr(data, alias)
    return PullRequestPayload.model_validate(raw_pr) if raw_pr is not None else None


def gql_parse_failed_checks(
    data: Mapping[str, Any], *, alias: str = "repository"
) -> tuple[CheckFailure, ...]:
    """Extract failing check runs and status contexts from a failed-checks response."""
    raw_pr = _raw_pr(data, alias)
    if raw_pr is None:
        return ()
    rollup = _latest_rollup(raw_pr.get("commits"))
    contexts = rollup.get("contexts")
    nodes = contexts.get("nodes") if isinstance(contexts, Mapping) else None
    if not isinstance(nodes, list):
        return ()
    parsed = _parse_items(
        _CHECK_CONTEXT_ADAPTER.validate_python, nodes, label="check context", quiet=True
    )
    return tuple(f for item in parsed if (f := item.to_failure()) is not None)


def gql_parse_timeline(
    nodes: Sequence[Any], *, pr: PullRequestRef | None = None
) -> tuple[TimelineDetail, ...]:
    """Project timeline nodes, skipping unreadable/unknown items to advance cursors."""
    parsed = _parse_items(
        _TIMELINE_ADAPTER.validate_python, nodes, label="timeline item", pr=pr
    )
    return tuple(d for item in parsed if (d := item.to_detail()) is not None)


def gql_parse_errors(raw_errors: Any) -> tuple["GraphqlError", ...]:
    """Normalize the ``errors`` field of a GraphQL response."""
    if not raw_errors:
        return ()
    items = raw_errors if isinstance(raw_errors, list) else [raw_errors]
    return tuple(
        GraphqlError.model_validate(item)
        if isinstance(item, Mapping)
        else GraphqlError(message="GraphQL error")
        for item in items
    )


def rest_parse_review_comments(
    records: Sequence[Any], *, pr: PullRequestRef | None = None
) -> tuple[ThreadCommentDetail, ...]:
    """Project REST review comments, skipping malformed records with a warning."""
    parsed = _parse_items(
        _ReviewCommentNode.model_validate, records, label="review comment", pr=pr
    )
    return tuple(item.to_detail() for item in parsed)


def tolerant_enum(
    enum_type: type[EnumT],
    default: EnumT,
    *,
    blank: EnumT | None = None,
) -> BeforeValidator:
    """Map unknown or invalid enum values to ``default`` (or ``blank``)."""
    return BeforeValidator(lambda v: coerce_enum(enum_type, v, default, blank=blank))


# --- Wire models --------------------------------------------------------------


def _raw_pr(data: Mapping[str, Any], alias: str) -> Mapping[str, Any] | None:
    repo = data.get(alias)
    raw_pr = repo.get("pullRequest") if isinstance(repo, Mapping) else None
    return raw_pr if isinstance(raw_pr, Mapping) else None


def _parse_bigint(value: Any) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str):
        with contextlib.suppress(ValueError):
            return int(value)
    return None


def _latest_rollup(commits: Any) -> Mapping[str, Any]:
    nodes = commits.get("nodes") if isinstance(commits, Mapping) else None
    if not isinstance(nodes, list):
        return {}
    dicts = [node for node in nodes if isinstance(node, Mapping)]
    commit = dicts[-1].get("commit") if dicts else None
    rollup = commit.get("statusCheckRollup") if isinstance(commit, Mapping) else None
    return rollup if isinstance(rollup, Mapping) else {}


def _pending_review_ids(reviews: Any) -> frozenset[int]:
    nodes = reviews.get("nodes") if isinstance(reviews, Mapping) else None
    if not isinstance(nodes, list):
        return frozenset()
    return frozenset(
        rid
        for node in nodes
        if isinstance(node, Mapping)
        and (rid := _parse_bigint(node.get("fullDatabaseId"))) is not None
        and rid > 0
    )


def _parse_optional_utc_iso(value: Any) -> datetime.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    with contextlib.suppress(ValueError):
        return parse_utc_iso(value)
    return None


def _requested_reviewer_name(value: Any) -> str:
    if not isinstance(value, Mapping):
        return ""
    for key in ("login", "name"):
        name = value.get(key)
        if isinstance(name, str) and name.strip():
            return name.strip()
    return ""


_Str = Annotated[str, BeforeValidator(lambda v: v if isinstance(v, str) else "")]
_OptInt = Annotated[
    int | None, BeforeValidator(lambda v: v if type(v) is int else None)
]
_BigInt = Annotated[int | None, BeforeValidator(_parse_bigint)]
_Bool = Annotated[bool, BeforeValidator(bool)]
_IsoUtc = Annotated[datetime.datetime, BeforeValidator(parse_utc_iso)]
_OptIsoUtc = Annotated[
    datetime.datetime | None, BeforeValidator(_parse_optional_utc_iso)
]
_RawList = Annotated[
    list[Any], BeforeValidator(lambda v: list(v) if isinstance(v, list) else [])
]
_PositiveInt = Annotated[StrictInt, Field(ge=1)]


class _WireModel(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True, populate_by_name=True)


class PageInfo(_WireModel):
    has_next_page: _Bool = Field(default=False, alias="hasNextPage")
    end_cursor: Annotated[
        str | None, BeforeValidator(lambda v: v if isinstance(v, str) and v else None)
    ] = Field(default=None, alias="endCursor")


class GraphqlError(_WireModel):
    message: Annotated[
        str,
        BeforeValidator(lambda v: v if isinstance(v, str) and v else "GraphQL error"),
    ] = "GraphQL error"
    type: _Str = ""
    path: Annotated[
        tuple[Any, ...],
        BeforeValidator(lambda v: tuple(v) if isinstance(v, (list, tuple)) else ()),
    ] = ()

    @property
    def is_rate_limited(self) -> bool:
        return self.type == "RATE_LIMITED" or "rate limit" in self.message.lower()


class PullRequestPayload(_WireModel):
    url: _Str = ""
    title: Annotated[
        str,
        BeforeValidator(
            lambda v: v if isinstance(v, str) and v.strip() else "(untitled)"
        ),
    ] = "(untitled)"
    state: Annotated[
        PullRequestStatus, tolerant_enum(PullRequestStatus, PullRequestStatus.UNKNOWN)
    ] = PullRequestStatus.UNKNOWN
    merged: _Bool = False
    mergeable: Annotated[
        Mergeability, tolerant_enum(Mergeability, Mergeability.UNKNOWN)
    ] = Mergeability.UNKNOWN
    merge_state: Annotated[
        MergeState, tolerant_enum(MergeState, MergeState.UNKNOWN)
    ] = Field(default=MergeState.UNKNOWN, alias="mergeStateStatus")
    head_oid: _Str = Field(default="", alias="headRefOid")
    updated_at: _Str = Field(default="", alias="updatedAt")
    checks: Annotated[CheckState, tolerant_enum(CheckState, CheckState.UNKNOWN)] = (
        CheckState.UNKNOWN
    )
    timeline_nodes: tuple[Any, ...] = ()
    timeline_page: PageInfo = PageInfo()
    pending_review_ids: frozenset[int] = frozenset()

    @model_validator(mode="before")
    @classmethod
    def _flatten_connections(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        timeline = data.get("timelineItems")
        tl_map = timeline if isinstance(timeline, Mapping) else {}
        tl_nodes = tl_map.get("nodes")
        tl_page = tl_map.get("pageInfo")
        defaults = {
            "checks": _latest_rollup(data.get("commits")).get("state"),
            "timeline_nodes": tuple(tl_nodes) if isinstance(tl_nodes, list) else (),
            "timeline_page": tl_page if isinstance(tl_page, Mapping) else {},
            "pending_review_ids": _pending_review_ids(data.get("reviews")),
        }
        return {**defaults, **data}

    def to_snapshot(self) -> PullRequestSnapshot:
        return PullRequestSnapshot(
            status=PullRequestStatus.MERGED if self.merged else self.state,
            mergeable=self.mergeable,
            merge_state=self.merge_state,
            head_oid=self.head_oid,
            checks=self.checks,
            title=self.title,
            url=self.url,
        )


class ViewerPullRequestsPage(_WireModel):
    pull_requests: tuple[AuthoredPullRequest, ...] = ()
    page_info: PageInfo = PageInfo()


class _ViewerLogin(_WireModel):
    login: Annotated[StrictStr, Field(min_length=1)] = Field(
        validation_alias=AliasPath("viewer", "login")
    )


class _ViewerPullRequests(_WireModel):
    nodes: _RawList = Field(
        default_factory=list,
        validation_alias=AliasPath("viewer", "pullRequests", "nodes"),
    )
    page_info: Annotated[
        PageInfo, BeforeValidator(lambda v: v if isinstance(v, Mapping) else {})
    ] = Field(
        default_factory=PageInfo,
        validation_alias=AliasPath("viewer", "pullRequests", "pageInfo"),
    )

    @model_validator(mode="before")
    @classmethod
    def _require_connection(cls, data: Any) -> Any:
        viewer = data.get("viewer") if isinstance(data, Mapping) else None
        prs = viewer.get("pullRequests") if isinstance(viewer, Mapping) else None
        if not isinstance(prs, Mapping):
            raise ValueError("Missing viewer.pullRequests connection.")
        return data


class _PullRequestCommitNode(_WireModel):
    typename: Literal["PullRequestCommit"] = Field(alias="__typename")
    headline: _Str = Field(
        default="", validation_alias=AliasPath("commit", "messageHeadline")
    )
    actor: _Str = Field(
        default="", validation_alias=AliasPath("commit", "author", "name")
    )

    def to_detail(self) -> CommitDetail:
        return CommitDetail(headline=self.headline, actor=self.actor)


class _PullRequestReviewNode(_WireModel):
    typename: Literal["PullRequestReview"] = Field(alias="__typename")
    review_id: _BigInt = Field(default=None, alias="fullDatabaseId")
    state: Annotated[
        ReviewState,
        tolerant_enum(ReviewState, ReviewState.UNKNOWN, blank=ReviewState.REVIEWED),
    ] = ReviewState.REVIEWED
    body: _Str = ""
    url: _Str = ""
    actor: _Str = Field(default="", validation_alias=AliasPath("author", "login"))

    def to_detail(self) -> ReviewDetail | None:
        if self.state is ReviewState.PENDING:
            return None
        return ReviewDetail(
            actor=self.actor,
            state=self.state,
            body=self.body,
            review_id=self.review_id,
            url=self.url,
        )


class _IssueCommentNode(_WireModel):
    typename: Literal["IssueComment"] = Field(alias="__typename")
    comment_id: _BigInt = Field(default=None, alias="fullDatabaseId")
    body: _Str = ""
    url: _Str = ""
    actor: _Str = Field(default="", validation_alias=AliasPath("author", "login"))

    def to_detail(self) -> CommentDetail:
        return CommentDetail(
            actor=self.actor, body=self.body, comment_id=self.comment_id, url=self.url
        )


class _LifecycleEventNode(_WireModel):
    typename: Literal["ClosedEvent", "ReopenedEvent", "MergedEvent"] = Field(
        alias="__typename"
    )
    actor: _Str = Field(default="", validation_alias=AliasPath("actor", "login"))

    def to_detail(self) -> LifecycleDetail:
        return LifecycleDetail(_LIFECYCLE_EVENTS[self.typename], self.actor)


class _ReviewRequestedEventNode(_WireModel):
    typename: Literal["ReviewRequestedEvent"] = Field(alias="__typename")
    actor: _Str = Field(default="", validation_alias=AliasPath("actor", "login"))
    requested_reviewer: Annotated[str, BeforeValidator(_requested_reviewer_name)] = (
        Field(default="", alias="requestedReviewer")
    )

    def to_detail(self) -> ReviewRequestedDetail:
        return ReviewRequestedDetail(
            actor=self.actor, requested_reviewer=self.requested_reviewer
        )


class _ReadyForReviewEventNode(_WireModel):
    typename: Literal["ReadyForReviewEvent"] = Field(alias="__typename")
    actor: _Str = Field(default="", validation_alias=AliasPath("actor", "login"))

    def to_detail(self) -> ReadyForReviewDetail:
        return ReadyForReviewDetail(actor=self.actor)


class _LabeledEventNode(_WireModel):
    typename: Literal["LabeledEvent"] = Field(alias="__typename")
    actor: _Str = Field(default="", validation_alias=AliasPath("actor", "login"))
    label: _Str = Field(default="", validation_alias=AliasPath("label", "name"))

    def to_detail(self) -> LabeledDetail:
        return LabeledDetail(label=self.label, actor=self.actor)


class _CheckRunNode(_WireModel):
    typename: Literal["CheckRun"] = Field(alias="__typename")
    name: _Str = ""
    conclusion: _Str = ""
    details_url: _Str = Field(default="", alias="detailsUrl")

    def to_failure(self) -> CheckFailure | None:
        if self.conclusion not in _FAILED_CHECK_CONCLUSIONS:
            return None
        return CheckFailure(
            name=self.name, conclusion=self.conclusion, url=self.details_url
        )


class _StatusContextNode(_WireModel):
    typename: Literal["StatusContext"] = Field(alias="__typename")
    context: _Str = ""
    state: _Str = ""
    target_url: _Str = Field(default="", alias="targetUrl")

    def to_failure(self) -> CheckFailure | None:
        if self.state not in _FAILED_STATUS_STATES:
            return None
        return CheckFailure(
            name=self.context, conclusion=self.state, url=self.target_url
        )


class _ReviewCommentNode(_WireModel):
    id: _PositiveInt
    created_at: _IsoUtc
    updated_at: _OptIsoUtc = None
    body: _Str = ""
    actor: _Str = Field(default="", validation_alias=AliasPath("user", "login"))
    pull_request_review_id: _OptInt = None
    path: _Str = ""
    line: _OptInt = None
    original_line: _OptInt = None
    diff_hunk: _Str = ""
    in_reply_to_id: _OptInt = None
    html_url: _Str = ""

    def to_detail(self) -> ThreadCommentDetail:
        return ThreadCommentDetail(
            comment_id=self.id,
            body=self.body,
            actor=self.actor,
            review_id=self.pull_request_review_id,
            in_reply_to_id=self.in_reply_to_id,
            path=self.path,
            line=self.line if self.line is not None else self.original_line,
            diff_hunk=self.diff_hunk,
            url=self.html_url,
            created_at=self.created_at,
            updated_at=self.updated_at,
        )


class _AuthoredPullRequestNode(_WireModel):
    number: _PositiveInt
    head_branch: StrictStr = Field(alias="headRefName")
    owner: StrictStr = Field(validation_alias=AliasPath("repository", "owner", "login"))
    repo: StrictStr = Field(validation_alias=AliasPath("repository", "name"))

    def to_authored(self) -> AuthoredPullRequest:
        return AuthoredPullRequest(
            pr=PullRequestRef(self.owner, self.repo, self.number),
            head_branch=self.head_branch,
        )


# --- Fault-isolated per-node validation ---------------------------------------


def _parse_items(
    validate: Callable[[Any], Any],
    items: Sequence[Any],
    *,
    label: str,
    pr: PullRequestRef | None = None,
    skip_none: bool = False,
    quiet: bool = False,
) -> list[Any]:
    parsed: list[Any] = []
    suffix = f" for {pr}" if pr is not None else ""
    for item in items:
        if skip_none and item is None:
            continue
        if not isinstance(item, Mapping):
            if not quiet:
                logger.warning(
                    "Skipped unreadable GitHub %s%s: %r", label, suffix, item
                )
            continue
        try:
            parsed.append(validate(item))
        except (ValidationError, ValueError) as exc:
            if not quiet:
                detail = item.get("__typename") if "__typename" in item else exc
                logger.warning("Skipped GitHub %s%s: %s", label, suffix, detail)
    return parsed


def _literal_typenames(union_type: Any) -> frozenset[str]:
    base = get_args(union_type)[0]
    names: set[str] = set()
    for model in get_args(base):
        names.update(get_args(model.model_fields["typename"].annotation))
    return frozenset(names)


_TimelineNode: TypeAlias = Annotated[
    _PullRequestCommitNode
    | _PullRequestReviewNode
    | _IssueCommentNode
    | _LifecycleEventNode
    | _ReviewRequestedEventNode
    | _ReadyForReviewEventNode
    | _LabeledEventNode,
    Field(discriminator="typename"),
]
_CheckContextNode: TypeAlias = Annotated[
    _CheckRunNode | _StatusContextNode,
    Field(discriminator="typename"),
]

_TIMELINE_ADAPTER: TypeAdapter[_TimelineNode] = TypeAdapter(_TimelineNode)
_CHECK_CONTEXT_ADAPTER: TypeAdapter[_CheckContextNode] = TypeAdapter(_CheckContextNode)

TIMELINE_TYPENAMES: frozenset[str] = _literal_typenames(_TimelineNode)
CHECK_CONTEXT_TYPENAMES: frozenset[str] = _literal_typenames(_CheckContextNode)

_FAILED_CHECK_CONCLUSIONS = frozenset(
    {"FAILURE", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "CANCELLED"}
)
_FAILED_STATUS_STATES = frozenset({"FAILURE", "ERROR"})
_LIFECYCLE_EVENTS: dict[str, ActivityKind] = {
    "ClosedEvent": ActivityKind.CLOSED,
    "ReopenedEvent": ActivityKind.REOPENED,
    "MergedEvent": ActivityKind.MERGED,
}
