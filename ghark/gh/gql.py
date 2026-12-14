"""GitHub GraphQL query builders and operations."""

from collections.abc import Mapping, Sequence
from typing import Any, TypeAlias

from graphql_query import (
    Argument,
    Field,
    Fragment,
    InlineFragment,
    Operation,
    Query,
    Variable,
)

from ..models import WatchState

__all__ = [
    "gql_activity",
    "gql_args",
    "gql_baseline",
    "gql_batch_activity",
    "gql_connection",
    "gql_enum",
    "gql_enums",
    "gql_failed_checks",
    "gql_field",
    "gql_latest_commit_rollup",
    "gql_on",
    "gql_pr_operation",
    "gql_pr_snapshot",
    "gql_pull_request",
    "gql_timeline_connection",
    "gql_timeline_item",
    "gql_viewer_login",
    "gql_viewer_pull_requests",
]


FieldItem: TypeAlias = str | Field | InlineFragment | Fragment


def gql_pr_snapshot() -> Fragment:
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
            gql_latest_commit_rollup("state"),
        ],
    )


def gql_timeline_item() -> Fragment:
    return Fragment(
        name="TimelineItem",
        type="PullRequestTimelineItems",
        fields=[frag for _, frag in gql_timeline_specs()],
    )


def gql_timeline_connection(
    *,
    after: Variable,
    first: int = 100,
    item_fragment: Fragment | None = None,
) -> Field:
    """Build the `timelineItems` connection for PR activity polling."""
    specs = gql_timeline_specs()
    item = item_fragment or Fragment(
        name="TimelineItem",
        type="PullRequestTimelineItems",
        fields=[frag for _, frag in specs],
    )
    return gql_connection(
        "timelineItems",
        first=first,
        after=after,
        itemTypes=gql_enums(*(item_type for item_type, _ in specs)),
        typename=True,
        nodes=(item,),
        page_info=("hasNextPage", "endCursor"),
    )


def gql_viewer_login() -> Operation:
    q = [Query(name="viewer", fields=["login"])]
    return Operation(type="query", queries=q)


def gql_viewer_pull_requests() -> Operation:
    viewer = Query(
        name="viewer",
        fields=[
            gql_connection(
                "pullRequests",
                states=gql_enum("OPEN"),
                first=100,
                after=AFTER,
                nodes=(
                    "number",
                    "headRefName",
                    gql_field("repository", "name", gql_field("owner", "login")),
                ),
                page_info=("hasNextPage", "endCursor"),
            )
        ],
    )
    return Operation(
        type="query",
        name="ViewerPullRequests",
        variables=[AFTER],
        queries=[viewer],
    )


def gql_baseline() -> Operation:
    fragment = gql_pr_snapshot()
    return gql_pr_operation(
        "PullRequest",
        fragment,
        gql_connection("timelineItems", last=1, page_info=("endCursor",)),
        gql_connection(
            "reviews",
            states=gql_enums("PENDING"),
            first=10,
            nodes=("fullDatabaseId",),
        ),
        fragments=(fragment,),
    )


def gql_activity() -> Operation:
    snapshot = gql_pr_snapshot()
    timeline_item = gql_timeline_item()
    return gql_pr_operation(
        "PullRequestEvents",
        snapshot,
        gql_timeline_connection(after=AFTER, item_fragment=timeline_item),
        extra_vars=(AFTER,),
        fragments=(snapshot, timeline_item),
    )


def gql_failed_checks() -> Operation:
    return gql_pr_operation(
        "PullRequestFailedChecks",
        gql_latest_commit_rollup(
            gql_connection(
                "contexts",
                last=100,
                typename=True,
                nodes=(
                    gql_on("CheckRun", "name", "conclusion", "detailsUrl"),
                    gql_on("StatusContext", "context", "state", "targetUrl"),
                ),
            )
        ),
    )


def gql_pr_operation(
    name: str,
    *fields: FieldItem,
    extra_vars: Sequence[Variable] = (),
    fragments: Sequence[Fragment] = (),
) -> Operation:
    """Build a single-PR GraphQL query operation."""
    return Operation(
        type="query",
        name=name,
        variables=[OWNER, NAME, NUMBER, *extra_vars],
        queries=[
            gql_pull_request(
                *fields,
                owner=OWNER,
                name=NAME,
                number=NUMBER,
            )
        ],
        fragments=list(fragments),
    )


def gql_pull_request(
    *fields: FieldItem,
    owner: Variable,
    name: Variable,
    number: Variable,
    alias: str | None = None,
) -> Query:
    """Build a `repository(owner, name) { pullRequest(number) { ... } }` query."""
    return Query(
        name="repository",
        alias=alias,
        arguments=gql_args({"owner": owner, "name": name}),
        fields=[gql_field("pullRequest", *fields, number=number)],
    )


def gql_batch_activity(
    watches: Sequence[WatchState],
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
        variables[f"after{i}"] = watch.timeline_cursor
    return _batch_activity_operation(len(watches), first), variables


def _pr_vars(suffix: str = "") -> tuple[Variable, Variable, Variable, Variable]:
    return (
        Variable(name=f"owner{suffix}", type="String!"),
        Variable(name=f"name{suffix}", type="String!"),
        Variable(name=f"number{suffix}", type="Int!"),
        Variable(name=f"after{suffix}", type="String"),
    )


OWNER, NAME, NUMBER, AFTER = _pr_vars()


def gql_timeline_specs() -> tuple[tuple[str, InlineFragment], ...]:
    commit = (
        "PULL_REQUEST_COMMIT",
        gql_on(
            "PullRequestCommit",
            gql_field("commit", "messageHeadline", gql_field("author", "name")),
        ),
    )
    review = (
        "PULL_REQUEST_REVIEW",
        gql_on(
            "PullRequestReview",
            "fullDatabaseId",
            "state",
            "body",
            "url",
            gql_field("author", "login"),
        ),
    )
    issue_comment = (
        "ISSUE_COMMENT",
        gql_on(
            "IssueComment",
            "fullDatabaseId",
            "body",
            "url",
            gql_field("author", "login"),
        ),
    )
    closed = ("CLOSED_EVENT", gql_on("ClosedEvent", gql_field("actor", "login")))
    reopened = ("REOPENED_EVENT", gql_on("ReopenedEvent", gql_field("actor", "login")))
    merged = ("MERGED_EVENT", gql_on("MergedEvent", gql_field("actor", "login")))
    return (commit, review, issue_comment, closed, reopened, merged)


def gql_enum(value: str) -> str:
    """Return an unquoted GraphQL enum literal value."""
    return value


def gql_enums(*values: str) -> str:
    """Format GraphQL enum literals as an unquoted list argument value."""
    return "[" + ", ".join(values) + "]"


def gql_on(type_: str, *fields: FieldItem) -> InlineFragment:
    """Build an inline GraphQL type-condition fragment."""
    return InlineFragment(type=type_, fields=list(fields))


def gql_args(mapping: Mapping[str, Any]) -> list[Argument]:
    items = ((k, v) for k, v in mapping.items() if v is not None)
    return [Argument(name=name, value=value) for name, value in items]


def gql_field(name: str, *fields: FieldItem, **args: Any) -> Field:
    """Build a GraphQL field with optional arguments and sub-fields."""
    return Field(name=name, arguments=gql_args(args), fields=list(fields))


def gql_connection(
    name: str,
    *,
    nodes: Sequence[FieldItem] = (),
    page_info: Sequence[str] = (),
    typename: bool = False,
    **args: Any,
) -> Field:
    """Build a GitHub Relay-style connection field (`nodes` and/or `pageInfo`)."""
    subfields: list[FieldItem] = []
    if nodes:
        subfields.append(Field(name="nodes", fields=list(nodes), typename=typename))
    if page_info:
        subfields.append(Field(name="pageInfo", fields=list(page_info)))
    return Field(name=name, arguments=gql_args(args), fields=subfields)


def gql_latest_commit_rollup(*fields: FieldItem) -> Field:
    """Build the latest commit `statusCheckRollup` selection."""
    return gql_connection(
        "commits",
        last=1,
        nodes=(gql_field("commit", gql_field("statusCheckRollup", *fields)),),
    )


def _batch_activity_operation(count: int, first: int) -> Operation:
    snapshot = gql_pr_snapshot()
    timeline_item = gql_timeline_item()
    defs: list[Variable] = []
    queries: list[Query] = []
    for i in range(count):
        owner, name, number, after = _pr_vars(str(i))
        defs.extend((owner, name, number, after))
        queries.append(
            gql_pull_request(
                snapshot,
                gql_timeline_connection(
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
