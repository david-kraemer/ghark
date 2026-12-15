"""Pydantic v2 wire-response schemas for GitHub GraphQL and REST payloads."""

import contextlib
import datetime
import enum
import logging
from collections.abc import Callable, Mapping, Sequence
from typing import Annotated, Any, Literal, get_args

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
    ObservedReviewComment,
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
    "gql_has_pull_request",
    "gql_parse_check_contexts",
    "gql_parse_errors",
    "gql_parse_failed_checks",
    "gql_parse_pull_request",
    "gql_parse_timeline",
    "gql_parse_timeline_with_timestamps",
    "gql_parse_viewer_login",
    "gql_parse_viewer_pull_requests",
    "rest_parse_review_comments",
]

logger = logging.getLogger("ghark")


# --- Public wire-boundary parsers (mirroring gh/gql.py) -----------------------


def gql_has_pull_request(data: Mapping[str, Any], *, alias: str = "repository") -> bool:
    """Return whether ``data[alias].pullRequest`` is a mapping without validating it."""
    return isinstance(_pull_request_node(data, alias), Mapping)


def gql_parse_viewer_login(data: Mapping[str, Any]) -> str:
    """Extract the viewer's login from a ``gql_viewer_login()`` response."""
    return _ViewerLogin.model_validate(data).login


def gql_parse_viewer_pull_requests(
    data: Mapping[str, Any],
) -> "_ViewerPullRequestsPage":
    """Extract one page of authored PRs from ``gql_viewer_pull_requests()``."""
    connection = _ViewerPullRequests.model_validate(data).pull_requests
    authored = _parse_items(
        _AuthoredPullRequestNode.model_validate,
        connection.nodes,
        label="authored pull request",
        skip_none=True,
    )
    return _ViewerPullRequestsPage(
        pull_requests=tuple(item.to_authored() for item in authored),
        page_info=connection.page_info,
    )


def gql_parse_pull_request(
    data: Mapping[str, Any], *, alias: str = "repository"
) -> "PullRequestPayload | None":
    """Extract and validate ``data[alias].pullRequest``, or ``None`` if absent."""
    raw_pr = _pull_request_node(data, alias)
    return PullRequestPayload.model_validate(raw_pr) if raw_pr is not None else None


def gql_parse_failed_checks(
    data: Mapping[str, Any], *, alias: str = "repository"
) -> tuple[CheckFailure, ...]:
    """Extract failing check runs and status contexts from a failed-checks response."""
    failures, _ = gql_parse_check_contexts(data, alias=alias)
    return failures


def gql_parse_check_contexts(
    data: Mapping[str, Any], *, alias: str = "repository"
) -> tuple[tuple[CheckFailure, ...], bool]:
    """Extract failing checks and whether any check contexts are still pending."""
    raw_pr = _pull_request_node(data, alias)
    if raw_pr is None:
        return (), False
    nodes = _FailedChecksPayload.model_validate(raw_pr).context_nodes()
    parsed = _parse_items(
        _CHECK_CONTEXT_ADAPTER.validate_python, nodes, label="check context", quiet=True
    )
    failures = tuple(f for item in parsed if (f := item.to_failure()) is not None)
    has_pending = any(item.is_pending for item in parsed)
    return failures, has_pending


def gql_parse_timeline(
    nodes: Sequence[Any], *, pr: PullRequestRef | None = None
) -> tuple[TimelineDetail, ...]:
    """Project timeline nodes, skipping unreadable/unknown items to advance cursors."""
    details, _ = gql_parse_timeline_with_timestamps(nodes, pr=pr)
    return details


def gql_parse_timeline_with_timestamps(
    nodes: Sequence[Any], *, pr: PullRequestRef | None = None
) -> tuple[tuple[TimelineDetail, ...], tuple[datetime.datetime | None, ...]]:
    """Project timeline nodes along with their optional UTC event timestamps."""
    parsed = _parse_items(
        _TIMELINE_ADAPTER.validate_python, nodes, label="timeline item", pr=pr
    )
    details: list[TimelineDetail] = []
    timestamps: list[datetime.datetime | None] = []
    for item in parsed:
        detail = item.to_detail()
        if detail is not None:
            details.append(detail)
            timestamps.append(item.event_timestamp)
    return tuple(details), tuple(timestamps)


def gql_parse_errors(raw_errors: Any) -> "tuple[GraphqlError, ...]":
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
) -> tuple[ObservedReviewComment, ...]:
    """Project REST review comments, skipping malformed records with a warning."""
    parsed = _parse_items(
        _ReviewCommentNode.model_validate, records, label="review comment", pr=pr
    )
    return tuple(item.to_observed() for item in parsed)


# --- Wire models --------------------------------------------------------------


def _tolerant_enum[E: enum.StrEnum](
    enum_type: type[E],
    default: E,
    *,
    blank: E | None = None,
) -> BeforeValidator:
    """Map unknown or invalid enum values to ``default`` (or ``blank``)."""
    return BeforeValidator(lambda v: coerce_enum(enum_type, v, default, blank=blank))


def _pull_request_node(data: Mapping[str, Any], alias: str) -> Any:
    repo = data.get(alias)
    return repo.get("pullRequest") if isinstance(repo, Mapping) else None


def _parse_bigint(value: Any) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str):
        with contextlib.suppress(ValueError):
            return int(value)
    return None


def _parse_optional_utc_iso(value: Any) -> datetime.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    with contextlib.suppress(ValueError):
        return parse_utc_iso(value)
    return None


def _parse_checks_state(value: Any) -> CheckState:
    if isinstance(value, (list, tuple)):
        rollup = _latest_rollup(value)
        return rollup.state if rollup is not None else CheckState.UNKNOWN
    return coerce_enum(CheckState, value, CheckState.UNKNOWN)


def _parse_pending_review_ids(value: Any) -> frozenset[int]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return frozenset()
    ids: set[int] = set()
    for item in value:
        rid = (
            _PendingReviewNode.model_validate(item).review_id
            if isinstance(item, Mapping)
            else _parse_bigint(item)
        )
        if rid is not None and rid > 0:
            ids.add(rid)
    return frozenset(ids)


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


_PageInfoField = Annotated[
    PageInfo,
    BeforeValidator(lambda v: v if isinstance(v, (Mapping, PageInfo)) else {}),
]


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

    @property
    def is_transient(self) -> bool:
        if self.is_rate_limited or self.type in _TRANSIENT_GQL_ERROR_TYPES:
            return True
        lowered = self.message.lower()
        return any(hint in lowered for hint in _TRANSIENT_GQL_ERROR_HINTS)


class PullRequestPayload(_WireModel):
    url: _Str = ""
    title: Annotated[
        str,
        BeforeValidator(
            lambda v: v if isinstance(v, str) and v.strip() else "(untitled)"
        ),
    ] = "(untitled)"
    state: Annotated[
        PullRequestStatus, _tolerant_enum(PullRequestStatus, PullRequestStatus.UNKNOWN)
    ] = PullRequestStatus.UNKNOWN
    merged: _Bool = False
    mergeable: Annotated[
        Mergeability, _tolerant_enum(Mergeability, Mergeability.UNKNOWN)
    ] = Mergeability.UNKNOWN
    merge_state: Annotated[
        MergeState, _tolerant_enum(MergeState, MergeState.UNKNOWN)
    ] = Field(default=MergeState.UNKNOWN, alias="mergeStateStatus")
    head_oid: _Str = Field(default="", alias="headRefOid")
    updated_at: _Str = Field(default="", alias="updatedAt")
    checks: Annotated[CheckState, BeforeValidator(_parse_checks_state)] = Field(
        default=CheckState.UNKNOWN,
        validation_alias=AliasPath("commits", "nodes"),
    )
    timeline_nodes: Annotated[
        tuple[Any, ...],
        BeforeValidator(lambda v: tuple(v) if isinstance(v, (list, tuple)) else ()),
    ] = Field(
        default=(),
        validation_alias=AliasPath("timelineItems", "nodes"),
    )
    timeline_page: _PageInfoField = Field(
        default_factory=PageInfo,
        validation_alias=AliasPath("timelineItems", "pageInfo"),
    )
    pending_review_ids: Annotated[
        frozenset[int], BeforeValidator(_parse_pending_review_ids)
    ] = Field(
        default_factory=frozenset,
        validation_alias=AliasPath("reviews", "nodes"),
    )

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


class _StatusCheckRollup(_WireModel):
    state: Annotated[CheckState, _tolerant_enum(CheckState, CheckState.UNKNOWN)] = (
        CheckState.UNKNOWN
    )
    context_nodes: _RawList = Field(
        default_factory=list, validation_alias=AliasPath("contexts", "nodes")
    )


class _CommitNode(_WireModel):
    rollup: Annotated[
        _StatusCheckRollup | None,
        BeforeValidator(lambda v: v if isinstance(v, Mapping) else None),
    ] = Field(default=None, validation_alias=AliasPath("commit", "statusCheckRollup"))


def _latest_rollup(commit_nodes: Sequence[Any]) -> _StatusCheckRollup | None:
    for node in reversed(commit_nodes):
        if isinstance(node, Mapping):
            return _CommitNode.model_validate(node).rollup
    return None


class _FailedChecksPayload(_WireModel):
    commit_nodes: _RawList = Field(
        default_factory=list, validation_alias=AliasPath("commits", "nodes")
    )

    def context_nodes(self) -> list[Any]:
        rollup = _latest_rollup(self.commit_nodes)
        return rollup.context_nodes if rollup is not None else []


class _PendingReviewNode(_WireModel):
    review_id: _BigInt = Field(default=None, alias="fullDatabaseId")


class _ViewerPullRequestsPage(_WireModel):
    pull_requests: tuple[AuthoredPullRequest, ...] = ()
    page_info: PageInfo = PageInfo()


class _ViewerLogin(_WireModel):
    login: Annotated[StrictStr, Field(min_length=1)] = Field(
        validation_alias=AliasPath("viewer", "login")
    )


class _PullRequestsConnection(_WireModel):
    nodes: _RawList = Field(default_factory=list)
    page_info: _PageInfoField = Field(default_factory=PageInfo, alias="pageInfo")


class _ViewerPullRequests(_WireModel):
    pull_requests: _PullRequestsConnection = Field(
        validation_alias=AliasPath("viewer", "pullRequests")
    )


class _PullRequestCommitNode(_WireModel):
    typename: Literal["PullRequestCommit"] = Field(alias="__typename")
    headline: _Str = Field(
        default="", validation_alias=AliasPath("commit", "messageHeadline")
    )
    actor: _Str = Field(
        default="", validation_alias=AliasPath("commit", "author", "name")
    )
    committed_at: _OptIsoUtc = Field(
        default=None, validation_alias=AliasPath("commit", "committedDate")
    )

    @property
    def event_timestamp(self) -> datetime.datetime | None:
        return self.committed_at

    def to_detail(self) -> CommitDetail:
        return CommitDetail(headline=self.headline, actor=self.actor)


class _PullRequestReviewNode(_WireModel):
    typename: Literal["PullRequestReview"] = Field(alias="__typename")
    review_id: _BigInt = Field(default=None, alias="fullDatabaseId")
    state: Annotated[
        ReviewState,
        _tolerant_enum(ReviewState, ReviewState.UNKNOWN, blank=ReviewState.REVIEWED),
    ] = ReviewState.REVIEWED
    body: _Str = ""
    url: _Str = ""
    actor: _Str = Field(default="", validation_alias=AliasPath("author", "login"))
    submitted_at: _OptIsoUtc = Field(default=None, alias="submittedAt")
    created_at: _OptIsoUtc = Field(default=None, alias="createdAt")

    @property
    def event_timestamp(self) -> datetime.datetime | None:
        return self.submitted_at or self.created_at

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
    created_at: _OptIsoUtc = Field(default=None, alias="createdAt")

    @property
    def event_timestamp(self) -> datetime.datetime | None:
        return self.created_at

    def to_detail(self) -> CommentDetail:
        return CommentDetail(
            actor=self.actor, body=self.body, comment_id=self.comment_id, url=self.url
        )


class _LifecycleEventNode(_WireModel):
    typename: Literal["ClosedEvent", "ReopenedEvent", "MergedEvent"] = Field(
        alias="__typename"
    )
    actor: _Str = Field(default="", validation_alias=AliasPath("actor", "login"))
    created_at: _OptIsoUtc = Field(default=None, alias="createdAt")

    @property
    def event_timestamp(self) -> datetime.datetime | None:
        return self.created_at

    def to_detail(self) -> LifecycleDetail:
        return LifecycleDetail(_LIFECYCLE_EVENTS[self.typename], self.actor)


class _RequestedReviewer(_WireModel):
    login: _Str = ""
    name: _Str = ""

    @property
    def display_name(self) -> str:
        return self.login.strip() or self.name.strip()


class _ReviewRequestedEventNode(_WireModel):
    typename: Literal["ReviewRequestedEvent"] = Field(alias="__typename")
    actor: _Str = Field(default="", validation_alias=AliasPath("actor", "login"))
    requested_reviewer: Annotated[
        _RequestedReviewer,
        BeforeValidator(lambda v: v if isinstance(v, Mapping) else {}),
    ] = Field(default_factory=_RequestedReviewer, alias="requestedReviewer")
    created_at: _OptIsoUtc = Field(default=None, alias="createdAt")

    @property
    def event_timestamp(self) -> datetime.datetime | None:
        return self.created_at

    def to_detail(self) -> ReviewRequestedDetail:
        return ReviewRequestedDetail(
            actor=self.actor,
            requested_reviewer=self.requested_reviewer.display_name,
        )


class _ReadyForReviewEventNode(_WireModel):
    typename: Literal["ReadyForReviewEvent"] = Field(alias="__typename")
    actor: _Str = Field(default="", validation_alias=AliasPath("actor", "login"))
    created_at: _OptIsoUtc = Field(default=None, alias="createdAt")

    @property
    def event_timestamp(self) -> datetime.datetime | None:
        return self.created_at

    def to_detail(self) -> ReadyForReviewDetail:
        return ReadyForReviewDetail(actor=self.actor)


class _LabeledEventNode(_WireModel):
    typename: Literal["LabeledEvent"] = Field(alias="__typename")
    actor: _Str = Field(default="", validation_alias=AliasPath("actor", "login"))
    label: _Str = Field(default="", validation_alias=AliasPath("label", "name"))
    created_at: _OptIsoUtc = Field(default=None, alias="createdAt")

    @property
    def event_timestamp(self) -> datetime.datetime | None:
        return self.created_at

    def to_detail(self) -> LabeledDetail:
        return LabeledDetail(label=self.label, actor=self.actor)


class _CheckRunNode(_WireModel):
    typename: Literal["CheckRun"] = Field(alias="__typename")
    name: _Str = ""
    status: _Str = ""
    conclusion: _Str = ""
    details_url: _Str = Field(default="", alias="detailsUrl")

    @property
    def is_pending(self) -> bool:
        return bool(self.status) and self.status != "COMPLETED"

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

    @property
    def is_pending(self) -> bool:
        return self.state in _PENDING_STATUS_STATES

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

    def to_observed(self) -> ObservedReviewComment:
        return ObservedReviewComment(
            comment=ThreadCommentDetail(
                comment_id=self.id,
                body=self.body,
                actor=self.actor,
                review_id=self.pull_request_review_id,
                in_reply_to_id=self.in_reply_to_id,
                path=self.path,
                line=self.line if self.line is not None else self.original_line,
                diff_hunk=self.diff_hunk,
                url=self.html_url,
            ),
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
                detail = _format_skip_detail(item, exc)
                logger.warning("Skipped GitHub %s%s: %s", label, suffix, detail)
    return parsed


def _format_skip_detail(
    item: Mapping[str, Any], exc: ValidationError | ValueError
) -> str:
    typename = item.get("__typename")
    if isinstance(exc, ValidationError):
        errors = exc.errors(include_url=False, include_input=False)
        if (
            "__typename" in item
            and errors
            and all(err.get("type") == "union_tag_invalid" for err in errors)
        ):
            return str(typename)
        reason = _format_validation_error(errors)
    else:
        reason = str(exc)
    return f"{typename} ({reason})" if "__typename" in item else reason


def _format_validation_error(errors: Sequence[Mapping[str, Any]]) -> str:
    parts = []
    for err in errors:
        loc = ".".join(str(part) for part in err.get("loc", ()))
        msg = str(err.get("msg", ""))
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts)


def _literal_typenames(union_type: Any) -> frozenset[str]:
    base = get_args(getattr(union_type, "__value__", union_type))[0]
    names: set[str] = set()
    for model in get_args(base):
        names.update(get_args(model.model_fields["typename"].annotation))
    return frozenset(names)


type _TimelineNode = Annotated[
    _PullRequestCommitNode
    | _PullRequestReviewNode
    | _IssueCommentNode
    | _LifecycleEventNode
    | _ReviewRequestedEventNode
    | _ReadyForReviewEventNode
    | _LabeledEventNode,
    Field(discriminator="typename"),
]
type _CheckContextNode = Annotated[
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
_PENDING_STATUS_STATES = frozenset({"PENDING", "EXPECTED"})
_TRANSIENT_GQL_ERROR_TYPES = frozenset({"INTERNAL", "SERVICE_UNAVAILABLE", "TIMEOUT"})
_TRANSIENT_GQL_ERROR_HINTS = (
    "something went wrong",
    "timeout",
    "timed out",
    "temporarily unavailable",
    "try again",
)
_LIFECYCLE_EVENTS: dict[str, ActivityKind] = {
    "ClosedEvent": ActivityKind.CLOSED,
    "ReopenedEvent": ActivityKind.REOPENED,
    "MergedEvent": ActivityKind.MERGED,
}
