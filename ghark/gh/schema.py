"""Pydantic v2 wire-response schemas for GitHub GraphQL and REST payloads."""

import contextlib
import dataclasses
import datetime
import enum
import logging
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Literal, TypeAlias, TypeVar, get_args

from pydantic import (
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
    LifecycleDetail,
    Mergeability,
    MergeState,
    PullRequestRef,
    PullRequestSnapshot,
    PullRequestStatus,
    ReviewComment,
    ReviewDetail,
    ReviewState,
    TimelineDetail,
)

__all__ = [
    "CHECK_CONTEXT_TYPENAMES",
    "TIMELINE_TYPENAMES",
    "GraphqlErrorItem",
    "PageInfo",
    "PullRequestRecord",
    "ViewerPullRequestsPage",
    "extract_pull_request",
    "parse_authored_pull_requests",
    "parse_failed_checks",
    "parse_graphql_errors",
    "parse_page_info",
    "parse_pending_review_ids",
    "parse_pull_request",
    "parse_review_comments",
    "parse_snapshot",
    "parse_timeline",
    "parse_viewer_login",
    "parse_viewer_pull_requests_page",
    "tolerant_enum",
]

logger = logging.getLogger("ghark")

EnumT = TypeVar("EnumT", bound=enum.StrEnum)
ModelT = TypeVar("ModelT", bound=BaseModel)


def tolerant_enum(
    enum_type: type[EnumT],
    default: EnumT,
    *,
    blank: EnumT | None = None,
) -> BeforeValidator:
    """Build a Pydantic validator coercing unknown or invalid values to ``default``.

    When ``blank`` is provided, missing/non-string/whitespace-only values map to
    ``blank`` while unrecognized non-empty strings map to ``default``.
    """

    def _coerce(value: Any) -> EnumT:
        if isinstance(value, enum_type):
            return value
        if isinstance(value, str):
            if blank is not None:
                stripped = value.strip()
                if not stripped:
                    return blank
                value = stripped
            with contextlib.suppress(ValueError):
                return enum_type(value)
            return default
        return default if blank is None else blank

    return BeforeValidator(_coerce)


@dataclasses.dataclass(frozen=True, slots=True)
class PageInfo:
    has_next_page: bool = False
    end_cursor: str | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class PullRequestRecord:
    snapshot: PullRequestSnapshot
    updated_at: str = ""
    timeline_nodes: tuple[Any, ...] = ()
    timeline_page: PageInfo = PageInfo()
    pending_review_ids: frozenset[int] = frozenset()


@dataclasses.dataclass(frozen=True, slots=True)
class ViewerPullRequestsPage:
    pull_requests: tuple[AuthoredPullRequest, ...] = ()
    page_info: PageInfo = PageInfo()


@dataclasses.dataclass(frozen=True, slots=True)
class GraphqlErrorItem:
    message: str
    type: str = ""
    path: tuple[Any, ...] = ()

    @property
    def is_rate_limited(self) -> bool:
        return self.type == "RATE_LIMITED" or "rate limit" in self.message.lower()


def extract_pull_request(
    data: Mapping[str, Any], *, alias: str = "repository"
) -> Mapping[str, Any] | None:
    """Extract the raw ``pullRequest`` mapping under ``data[alias]``, if present."""
    repo = data.get(alias)
    if not isinstance(repo, Mapping):
        return None
    raw_pr = repo.get("pullRequest")
    return raw_pr if isinstance(raw_pr, Mapping) else None


def parse_pull_request(raw: Mapping[str, Any]) -> PullRequestRecord:
    """Validate and project a GraphQL ``PullRequest`` record."""
    return PullRequestNode.model_validate(raw).to_record()


def parse_snapshot(raw: Mapping[str, Any]) -> PullRequestSnapshot:
    """Validate and project a GraphQL ``PullRequest`` record into a snapshot."""
    return PullRequestNode.model_validate(raw).to_snapshot()


def parse_pending_review_ids(raw_pr: Mapping[str, Any]) -> frozenset[int]:
    """Extract positive integer IDs of pending reviews from a PR GraphQL record."""
    return PullRequestNode.model_validate(raw_pr).pending_review_ids()


def parse_page_info(connection: Mapping[str, Any]) -> PageInfo:
    """Extract Relay ``pageInfo`` from a GraphQL connection mapping."""
    return _ConnectionPageEnvelope.model_validate(connection).page_info.to_page_info()


def parse_failed_checks(raw_pr: Mapping[str, Any]) -> tuple[CheckFailure, ...]:
    """Extract failing check runs and status contexts from a PR GraphQL record."""
    pr_node = PullRequestNode.model_validate(raw_pr)
    if not pr_node.commits.nodes:
        return ()
    contexts = pr_node.commits.nodes[-1].commit.status_check_rollup.contexts.nodes
    failures: list[CheckFailure] = []
    for node in contexts:
        if not isinstance(node, Mapping):
            continue
        try:
            parsed = _CHECK_CONTEXT_ADAPTER.validate_python(node)
        except ValidationError:
            continue
        if (failure := parsed.to_failure()) is not None:
            failures.append(failure)
    return tuple(failures)


def parse_timeline(
    nodes: Sequence[Any], *, pr: PullRequestRef | None = None
) -> tuple[TimelineDetail, ...]:
    """Project timeline nodes, skipping any this version cannot read.

    Each node is validated individually so an unreadable or unknown node is
    logged and skipped rather than failing the poll and wedging the cursor.

    A pending review is skipped silently; GitHub orders reviews by submission
    time, so the submitted review appears again after the cursor.
    """
    entries: list[TimelineDetail] = []
    suffix = f" for {pr}" if pr is not None else ""
    for node in nodes:
        if not isinstance(node, Mapping):
            logger.warning(
                "Skipped unreadable GitHub timeline item%s: %r", suffix, node
            )
            continue
        try:
            parsed = _TIMELINE_ADAPTER.validate_python(node)
        except ValidationError:
            logger.warning(
                "Skipped GitHub timeline item%s: %s",
                suffix,
                node.get("__typename"),
            )
            continue
        detail = parsed.to_detail()
        if detail is not None:
            entries.append(detail)
    return tuple(entries)


def parse_review_comments(
    records: Sequence[Any], *, pr: PullRequestRef | None = None
) -> tuple[ReviewComment, ...]:
    """Project REST review comments, skipping malformed records with a warning."""
    comments: list[ReviewComment] = []
    suffix = f" for {pr}" if pr is not None else ""
    for record in records:
        if not isinstance(record, Mapping):
            logger.warning(
                "Skipped unreadable GitHub review comment%s: %r", suffix, record
            )
            continue
        try:
            comments.append(
                _REVIEW_COMMENT_ADAPTER.validate_python(record).to_comment()
            )
        except (ValidationError, ValueError) as exc:
            logger.warning("Skipped malformed GitHub review comment%s: %s", suffix, exc)
    return tuple(comments)


def parse_authored_pull_requests(
    nodes: Sequence[Any],
) -> tuple[AuthoredPullRequest, ...]:
    """Project authored PR nodes, skipping nulls and malformed entries."""
    authored: list[AuthoredPullRequest] = []
    for node in nodes:
        if node is None:
            continue
        try:
            authored.append(_AUTHORED_PR_ADAPTER.validate_python(node).to_authored())
        except (ValidationError, ValueError) as exc:
            logger.warning("Skipped malformed authored pull request: %s", exc)
    return tuple(authored)


def parse_viewer_login(data: Mapping[str, Any]) -> str:
    """Extract the viewer's login from a ``gql_viewer_login()`` response."""
    return _ViewerLoginData.model_validate(data).viewer.login


def parse_viewer_pull_requests_page(data: Mapping[str, Any]) -> ViewerPullRequestsPage:
    """Extract one page of authored PRs from ``gql_viewer_pull_requests()``."""
    page = _ViewerPullRequestsData.model_validate(data).viewer.pull_requests
    return ViewerPullRequestsPage(
        pull_requests=parse_authored_pull_requests(page.nodes),
        page_info=page.page_info.to_page_info(),
    )


def parse_graphql_errors(raw_errors: Any) -> tuple[GraphqlErrorItem, ...]:
    """Normalize the ``errors`` field of a GraphQL response."""
    if not raw_errors:
        return ()
    items = raw_errors if isinstance(raw_errors, list) else [raw_errors]
    parsed: list[GraphqlErrorItem] = []
    for item in items:
        if isinstance(item, Mapping):
            parsed.append(_GraphqlErrorNode.model_validate(item).to_item())
        else:
            parsed.append(GraphqlErrorItem(message="GraphQL error"))
    return tuple(parsed)


def _coerce_str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _coerce_title(value: Any) -> str:
    return value if isinstance(value, str) and value.strip() else "(untitled)"


def _coerce_optional_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _coerce_error_message(value: Any) -> str:
    return value if isinstance(value, str) and value else "GraphQL error"


def _coerce_bool(value: Any) -> bool:
    return bool(value)


def _coerce_optional_int(value: Any) -> int | None:
    return value if type(value) is int else None


def _coerce_bigint(value: Any) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def _require_iso_datetime(value: Any) -> datetime.datetime:
    if not isinstance(value, str) or not value:
        raise ValueError("Timestamp must be an ISO 8601 string.")
    parsed = datetime.datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("Timestamp must include a timezone.")
    try:
        return parsed.astimezone(datetime.UTC)
    except OverflowError as exc:
        raise ValueError("Timestamp is out of UTC range.") from exc


def _null_to_dict(value: Any) -> Any:
    return value if isinstance(value, Mapping) else {}


def _null_to_list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list) else []


def _dict_list(value: Any) -> list[Any]:
    if not isinstance(value, list):
        return []
    return [entry for entry in value if isinstance(entry, Mapping)]


_Nested: TypeAlias = Annotated[ModelT, BeforeValidator(_null_to_dict)]
_OptStr = Annotated[str, BeforeValidator(_coerce_str)]
_TitleStr = Annotated[str, BeforeValidator(_coerce_title)]
_OptCursor = Annotated[str | None, BeforeValidator(_coerce_optional_str)]
_ErrorMessage = Annotated[str, BeforeValidator(_coerce_error_message)]
_CoercedBool = Annotated[bool, BeforeValidator(_coerce_bool)]
_OptInt = Annotated[int | None, BeforeValidator(_coerce_optional_int)]
_BigInt = Annotated[int | None, BeforeValidator(_coerce_bigint)]
_IsoUtcDatetime = Annotated[datetime.datetime, BeforeValidator(_require_iso_datetime)]
_RawNodes = Annotated[list[Any], BeforeValidator(_null_to_list)]
_PositiveInt = Annotated[StrictInt, Field(ge=1)]


class _WireModel(BaseModel):
    model_config = ConfigDict(extra="ignore")


class _Actor(_WireModel):
    login: _OptStr = ""


class _CommitAuthor(_WireModel):
    name: _OptStr = ""


class _CommitPayload(_WireModel):
    message_headline: _OptStr = Field(default="", alias="messageHeadline")
    author: _Nested[_CommitAuthor] = Field(default_factory=_CommitAuthor)


class PullRequestCommitNode(_WireModel):
    typename: Literal["PullRequestCommit"] = Field(alias="__typename")
    commit: _Nested[_CommitPayload] = Field(default_factory=_CommitPayload)

    def to_detail(self) -> CommitDetail:
        return CommitDetail(
            headline=self.commit.message_headline,
            actor=self.commit.author.name,
        )


class PullRequestReviewNode(_WireModel):
    typename: Literal["PullRequestReview"] = Field(alias="__typename")
    full_database_id: _BigInt = Field(default=None, alias="fullDatabaseId")
    state: Annotated[
        ReviewState,
        tolerant_enum(ReviewState, ReviewState.UNKNOWN, blank=ReviewState.REVIEWED),
    ] = ReviewState.REVIEWED
    body: _OptStr = ""
    url: _OptStr = ""
    author: _Nested[_Actor] = Field(default_factory=_Actor)

    def to_detail(self) -> ReviewDetail | None:
        if self.state is ReviewState.PENDING:
            return None
        return ReviewDetail(
            actor=self.author.login,
            state=self.state,
            body=self.body,
            review_id=self.full_database_id,
            url=self.url,
        )


class IssueCommentNode(_WireModel):
    typename: Literal["IssueComment"] = Field(alias="__typename")
    full_database_id: _BigInt = Field(default=None, alias="fullDatabaseId")
    body: _OptStr = ""
    url: _OptStr = ""
    author: _Nested[_Actor] = Field(default_factory=_Actor)

    def to_detail(self) -> CommentDetail:
        return CommentDetail(
            actor=self.author.login,
            body=self.body,
            comment_id=self.full_database_id,
            url=self.url,
        )


class LifecycleEventNode(_WireModel):
    typename: Literal["ClosedEvent", "ReopenedEvent", "MergedEvent"] = Field(
        alias="__typename"
    )
    actor: _Nested[_Actor] = Field(default_factory=_Actor)

    def to_detail(self) -> LifecycleDetail:
        return LifecycleDetail(_LIFECYCLE_EVENTS[self.typename], self.actor.login)


class CheckRunNode(_WireModel):
    typename: Literal["CheckRun"] = Field(alias="__typename")
    name: _OptStr = ""
    conclusion: _OptStr = ""
    details_url: _OptStr = Field(default="", alias="detailsUrl")

    def to_failure(self) -> CheckFailure | None:
        if self.conclusion not in _FAILED_CHECK_CONCLUSIONS:
            return None
        return CheckFailure(
            name=self.name,
            conclusion=self.conclusion,
            url=self.details_url,
        )


class StatusContextNode(_WireModel):
    typename: Literal["StatusContext"] = Field(alias="__typename")
    context: _OptStr = ""
    state: _OptStr = ""
    target_url: _OptStr = Field(default="", alias="targetUrl")

    def to_failure(self) -> CheckFailure | None:
        if self.state not in _FAILED_STATUS_STATES:
            return None
        return CheckFailure(
            name=self.context,
            conclusion=self.state,
            url=self.target_url,
        )


class ReviewCommentNode(_WireModel):
    id: _PositiveInt
    created_at: _IsoUtcDatetime
    body: _OptStr = ""
    user: _Nested[_Actor] = Field(default_factory=_Actor)
    pull_request_review_id: _OptInt = None
    path: _OptStr = ""
    line: _OptInt = None
    original_line: _OptInt = None
    diff_hunk: _OptStr = ""
    in_reply_to_id: _OptInt = None
    html_url: _OptStr = ""

    def to_comment(self) -> ReviewComment:
        return ReviewComment(
            comment_id=self.id,
            created_at=self.created_at,
            body=self.body,
            actor=self.user.login,
            review_id=self.pull_request_review_id,
            path=self.path,
            line=self.line if self.line is not None else self.original_line,
            diff_hunk=self.diff_hunk,
            in_reply_to_id=self.in_reply_to_id,
            url=self.html_url,
        )


class _RepoOwnerNode(_WireModel):
    login: StrictStr


class _RepositoryNode(_WireModel):
    name: StrictStr
    owner: _RepoOwnerNode


class AuthoredPullRequestNode(_WireModel):
    number: _PositiveInt
    head_ref_name: StrictStr = Field(alias="headRefName")
    repository: _RepositoryNode

    def to_authored(self) -> AuthoredPullRequest:
        return AuthoredPullRequest(
            pr=PullRequestRef(
                self.repository.owner.login,
                self.repository.name,
                self.number,
            ),
            head_branch=self.head_ref_name,
        )


class _PageInfoNode(_WireModel):
    has_next_page: _CoercedBool = Field(default=False, alias="hasNextPage")
    end_cursor: _OptCursor = Field(default=None, alias="endCursor")

    def to_page_info(self) -> PageInfo:
        return PageInfo(has_next_page=self.has_next_page, end_cursor=self.end_cursor)


class _ConnectionPageEnvelope(_WireModel):
    page_info: _Nested[_PageInfoNode] = Field(
        default_factory=_PageInfoNode, alias="pageInfo"
    )


class _ContextsConnection(_WireModel):
    nodes: _RawNodes = Field(default_factory=list)


class _RollupNode(_WireModel):
    state: Annotated[CheckState, tolerant_enum(CheckState, CheckState.UNKNOWN)] = (
        CheckState.UNKNOWN
    )
    contexts: _Nested[_ContextsConnection] = Field(default_factory=_ContextsConnection)


class _CommitRollupNode(_WireModel):
    status_check_rollup: _Nested[_RollupNode] = Field(
        default_factory=_RollupNode, alias="statusCheckRollup"
    )


class _CommitEdgeNode(_WireModel):
    commit: _Nested[_CommitRollupNode] = Field(default_factory=_CommitRollupNode)


class _CommitsConnection(_WireModel):
    nodes: Annotated[list[_CommitEdgeNode], BeforeValidator(_dict_list)] = Field(
        default_factory=list
    )


class _TimelineConnection(_WireModel):
    nodes: _RawNodes = Field(default_factory=list)
    page_info: _Nested[_PageInfoNode] = Field(
        default_factory=_PageInfoNode, alias="pageInfo"
    )


class _PendingReviewNode(_WireModel):
    full_database_id: _BigInt = Field(default=None, alias="fullDatabaseId")


class _ReviewsConnection(_WireModel):
    nodes: Annotated[list[_PendingReviewNode], BeforeValidator(_dict_list)] = Field(
        default_factory=list
    )


class PullRequestNode(_WireModel):
    url: _OptStr = ""
    title: _TitleStr = "(untitled)"
    state: Annotated[
        PullRequestStatus,
        tolerant_enum(PullRequestStatus, PullRequestStatus.UNKNOWN),
    ] = PullRequestStatus.UNKNOWN
    merged: _CoercedBool = False
    mergeable: Annotated[
        Mergeability, tolerant_enum(Mergeability, Mergeability.UNKNOWN)
    ] = Mergeability.UNKNOWN
    merge_state: Annotated[
        MergeState, tolerant_enum(MergeState, MergeState.UNKNOWN)
    ] = Field(default=MergeState.UNKNOWN, alias="mergeStateStatus")
    head_oid: _OptStr = Field(default="", alias="headRefOid")
    updated_at: _OptStr = Field(default="", alias="updatedAt")
    commits: _Nested[_CommitsConnection] = Field(default_factory=_CommitsConnection)
    timeline_items: _Nested[_TimelineConnection] = Field(
        default_factory=_TimelineConnection, alias="timelineItems"
    )
    reviews: _Nested[_ReviewsConnection] = Field(default_factory=_ReviewsConnection)

    def to_snapshot(self) -> PullRequestSnapshot:
        status = PullRequestStatus.MERGED if self.merged else self.state
        checks = (
            self.commits.nodes[-1].commit.status_check_rollup.state
            if self.commits.nodes
            else CheckState.UNKNOWN
        )
        return PullRequestSnapshot(
            status=status,
            mergeable=self.mergeable,
            merge_state=self.merge_state,
            head_oid=self.head_oid,
            checks=checks,
            title=self.title,
            url=self.url,
        )

    def pending_review_ids(self) -> frozenset[int]:
        return frozenset(
            node.full_database_id
            for node in self.reviews.nodes
            if node.full_database_id is not None and node.full_database_id > 0
        )

    def to_record(self) -> PullRequestRecord:
        return PullRequestRecord(
            snapshot=self.to_snapshot(),
            updated_at=self.updated_at,
            timeline_nodes=tuple(self.timeline_items.nodes),
            timeline_page=self.timeline_items.page_info.to_page_info(),
            pending_review_ids=self.pending_review_ids(),
        )


class _ViewerLoginNode(_WireModel):
    login: Annotated[StrictStr, Field(min_length=1)]


class _ViewerLoginData(_WireModel):
    viewer: _ViewerLoginNode


class _ViewerPullRequestsConnection(_WireModel):
    nodes: _RawNodes = Field(default_factory=list)
    page_info: _Nested[_PageInfoNode] = Field(
        default_factory=_PageInfoNode, alias="pageInfo"
    )


class _ViewerPullRequestsNode(_WireModel):
    pull_requests: _ViewerPullRequestsConnection = Field(alias="pullRequests")


class _ViewerPullRequestsData(_WireModel):
    viewer: _ViewerPullRequestsNode


class _GraphqlErrorNode(_WireModel):
    message: _ErrorMessage = "GraphQL error"
    type: _OptStr = ""
    path: _RawNodes = Field(default_factory=list)

    def to_item(self) -> GraphqlErrorItem:
        return GraphqlErrorItem(
            message=self.message,
            type=self.type,
            path=tuple(self.path),
        )


def _literal_typenames(union_type: Any) -> frozenset[str]:
    base = get_args(union_type)[0]
    names: set[str] = set()
    for model in get_args(base):
        annotation = model.model_fields["typename"].annotation
        names.update(get_args(annotation))
    return frozenset(names)


_TimelineNode: TypeAlias = Annotated[
    PullRequestCommitNode
    | PullRequestReviewNode
    | IssueCommentNode
    | LifecycleEventNode,
    Field(discriminator="typename"),
]
_CheckContextNode: TypeAlias = Annotated[
    CheckRunNode | StatusContextNode,
    Field(discriminator="typename"),
]

_TIMELINE_ADAPTER: TypeAdapter[_TimelineNode] = TypeAdapter(_TimelineNode)
_CHECK_CONTEXT_ADAPTER: TypeAdapter[_CheckContextNode] = TypeAdapter(_CheckContextNode)
_REVIEW_COMMENT_ADAPTER: TypeAdapter[ReviewCommentNode] = TypeAdapter(ReviewCommentNode)
_AUTHORED_PR_ADAPTER: TypeAdapter[AuthoredPullRequestNode] = TypeAdapter(
    AuthoredPullRequestNode
)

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
