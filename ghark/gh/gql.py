"""GitHub GraphQL query builders and operations."""

from collections.abc import Mapping, Sequence
from typing import Any, Protocol, TypeAlias

from graphql_query import (
    Argument,
    Field,
    Fragment,
    InlineFragment,
    Operation,
    Query,
    Variable,
)

from ..models import PullRequestRef, WatchCursors

__all__ = [
    "gql_activity",
    "gql_baseline",
    "gql_batch_activity",
    "gql_failed_checks",
    "gql_timeline_item",
    "gql_timeline_specs",
    "gql_viewer_login",
    "gql_viewer_pull_requests",
]


FieldItem: TypeAlias = str | Field | InlineFragment | Fragment


class _BatchWatch(Protocol):
    @property
    def pr(self) -> PullRequestRef: ...
    @property
    def cursors(self) -> WatchCursors: ...


# --- Operations ---------------------------------------------------------------


def gql_viewer_login() -> Operation:
    return Operation(type="query", queries=[Query(name="viewer", fields=["login"])])


def gql_viewer_pull_requests() -> Operation:
    viewer = Query(
        name="viewer",
        fields=[
            _connection(
                "pullRequests",
                states="OPEN",
                first=100,
                after=_AFTER,
                nodes=(
                    "number",
                    "headRefName",
                    _field("repository", "name", _field("owner", "login")),
                ),
                page_info=("hasNextPage", "endCursor"),
            )
        ],
    )
    return Operation(
        type="query",
        name="ViewerPullRequests",
        variables=[_AFTER],
        queries=[viewer],
    )


def gql_baseline() -> Operation:
    snapshot = _pr_snapshot()
    return _pr_operation(
        "PullRequest",
        snapshot,
        _connection("timelineItems", last=1, page_info=("endCursor",)),
        _connection(
            "reviews",
            states=_enums("PENDING"),
            first=10,
            nodes=("fullDatabaseId",),
        ),
        fragments=(snapshot,),
    )


def gql_activity() -> Operation:
    snapshot = _pr_snapshot()
    timeline_item = gql_timeline_item()
    return _pr_operation(
        "PullRequestEvents",
        snapshot,
        _timeline_connection(after=_AFTER, item_fragment=timeline_item),
        extra_vars=(_AFTER,),
        fragments=(snapshot, timeline_item),
    )


def gql_batch_activity(
    watches: Sequence[_BatchWatch],
    *,
    first: int = 20,
) -> tuple[Operation, dict[str, Any]]:
    """Build one aliased GraphQL query covering page 1 for every watch."""
    if not watches:
        raise ValueError("Batch activity query requires at least one watch.")
    variables: dict[str, Any] = {}
    for i, watch in enumerate(watches):
        variables[f"owner{i}"] = watch.pr.owner
        variables[f"name{i}"] = watch.pr.repo
        variables[f"number{i}"] = watch.pr.number
        variables[f"after{i}"] = watch.cursors.timeline
    return _batch_activity_operation(len(watches), first), variables


def _batch_activity_operation(count: int, first: int) -> Operation:
    snapshot = _pr_snapshot()
    timeline_item = gql_timeline_item()
    defs: list[Variable] = []
    queries: list[Query] = []
    for i in range(count):
        owner, name, number, after = _pr_vars(str(i))
        defs.extend((owner, name, number, after))
        queries.append(
            _pull_request(
                snapshot,
                _timeline_connection(
                    after=after, first=first, item_fragment=timeline_item
                ),
                owner=owner,
                name=name,
                number=number,
                alias=f"pr{i}",
            )
        )
    return Operation(
        type="query",
        name="PullRequestBatch",
        variables=defs,
        queries=queries,
        fragments=[snapshot, timeline_item],
    )


def gql_failed_checks() -> Operation:
    return _pr_operation(
        "PullRequestFailedChecks",
        _latest_commit_rollup(
            _connection(
                "contexts",
                last=100,
                typename=True,
                nodes=(
                    _on("CheckRun", "name", "conclusion", "detailsUrl"),
                    _on("StatusContext", "context", "state", "targetUrl"),
                ),
            )
        ),
    )


# --- Fragments & timeline specs -----------------------------------------------


def gql_timeline_item() -> Fragment:
    return Fragment(
        name="TimelineItem",
        type="PullRequestTimelineItems",
        fields=[frag for _, frag in gql_timeline_specs()],
    )


def gql_timeline_specs() -> tuple[tuple[str, InlineFragment], ...]:
    commit = (
        "PULL_REQUEST_COMMIT",
        _on(
            "PullRequestCommit",
            _field("commit", "messageHeadline", _field("author", "name")),
        ),
    )
    review = (
        "PULL_REQUEST_REVIEW",
        _on(
            "PullRequestReview",
            "fullDatabaseId",
            "state",
            "body",
            "url",
            _field("author", "login"),
        ),
    )
    issue_comment = (
        "ISSUE_COMMENT",
        _on(
            "IssueComment",
            "fullDatabaseId",
            "body",
            "url",
            _field("author", "login"),
        ),
    )
    closed = ("CLOSED_EVENT", _on("ClosedEvent", _field("actor", "login")))
    reopened = ("REOPENED_EVENT", _on("ReopenedEvent", _field("actor", "login")))
    merged = ("MERGED_EVENT", _on("MergedEvent", _field("actor", "login")))
    review_requested = (
        "REVIEW_REQUESTED_EVENT",
        _on(
            "ReviewRequestedEvent",
            _field("actor", "login"),
            _field(
                "requestedReviewer",
                _on("User", "login"),
                _on("Team", "name"),
                _on("Bot", "login"),
                _on("Mannequin", "login"),
            ),
        ),
    )
    ready_for_review = (
        "READY_FOR_REVIEW_EVENT",
        _on("ReadyForReviewEvent", _field("actor", "login")),
    )
    labeled = (
        "LABELED_EVENT",
        _on("LabeledEvent", _field("actor", "login"), _field("label", "name")),
    )
    return (
        commit,
        review,
        issue_comment,
        closed,
        reopened,
        merged,
        review_requested,
        ready_for_review,
        labeled,
    )


def _pr_snapshot() -> Fragment:
    return Fragment(
        name="PullRequestSnapshot",
        type="PullRequest",
        fields=[
            "url",
            "title",
            "state",
            "merged",
            "mergeable",
            "mergeStateStatus",
            "headRefOid",
            "updatedAt",
            _latest_commit_rollup("state"),
        ],
    )


def _timeline_connection(
    *,
    after: Variable,
    first: int = 100,
    item_fragment: Fragment | None = None,
) -> Field:
    item_types = _enums(*(item_type for item_type, _ in gql_timeline_specs()))
    return _connection(
        "timelineItems",
        first=first,
        after=after,
        itemTypes=item_types,
        typename=True,
        nodes=(item_fragment or gql_timeline_item(),),
        page_info=("hasNextPage", "endCursor"),
    )


# --- Builder primitives -------------------------------------------------------


def _pr_operation(
    name: str,
    *fields: FieldItem,
    extra_vars: Sequence[Variable] = (),
    fragments: Sequence[Fragment] = (),
) -> Operation:
    return Operation(
        type="query",
        name=name,
        variables=[_OWNER, _NAME, _NUMBER, *extra_vars],
        queries=[
            _pull_request(*fields, owner=_OWNER, name=_NAME, number=_NUMBER),
        ],
        fragments=list(fragments),
    )


def _pull_request(
    *fields: FieldItem,
    owner: Variable,
    name: Variable,
    number: Variable,
    alias: str | None = None,
) -> Query:
    return Query(
        name="repository",
        alias=alias,
        arguments=_args({"owner": owner, "name": name}),
        fields=[_field("pullRequest", *fields, number=number)],
    )


def _latest_commit_rollup(*fields: FieldItem) -> Field:
    return _connection(
        "commits",
        last=1,
        nodes=(_field("commit", _field("statusCheckRollup", *fields)),),
    )


def _connection(
    name: str,
    *,
    nodes: Sequence[FieldItem] = (),
    page_info: Sequence[str] = (),
    typename: bool = False,
    **args: Any,
) -> Field:
    subfields: list[FieldItem] = []
    if nodes:
        subfields.append(Field(name="nodes", fields=list(nodes), typename=typename))
    if page_info:
        subfields.append(Field(name="pageInfo", fields=list(page_info)))
    return Field(name=name, arguments=_args(args), fields=subfields)


def _field(name: str, *fields: FieldItem, **args: Any) -> Field:
    return Field(name=name, arguments=_args(args), fields=list(fields))


def _on(type_: str, *fields: FieldItem) -> InlineFragment:
    return InlineFragment(type=type_, fields=list(fields))


def _args(mapping: Mapping[str, Any]) -> list[Argument]:
    return [Argument(name=k, value=v) for k, v in mapping.items() if v is not None]


def _enums(*values: str) -> str:
    return "[" + ", ".join(values) + "]"


def _pr_vars(suffix: str = "") -> tuple[Variable, Variable, Variable, Variable]:
    return (
        Variable(name=f"owner{suffix}", type="String!"),
        Variable(name=f"name{suffix}", type="String!"),
        Variable(name=f"number{suffix}", type="Int!"),
        Variable(name=f"after{suffix}", type="String"),
    )


_OWNER, _NAME, _NUMBER, _AFTER = _pr_vars()
