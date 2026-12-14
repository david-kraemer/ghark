"""GitHub GraphQL query builders and rendered operations."""

import functools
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

from .models import WatchState

__all__ = [
    "ACTIVITY_QUERY",
    "BASELINE_QUERY",
    "FAILED_CHECKS_QUERY",
    "VIEWER_LOGIN_QUERY",
    "VIEWER_PULL_REQUESTS_QUERY",
    "batch_activity_query",
]

_FieldItem: TypeAlias = str | Field | InlineFragment | Fragment

_OWNER_VAR = Variable(name="owner", type="String!")
_NAME_VAR = Variable(name="name", type="String!")
_NUMBER_VAR = Variable(name="number", type="Int!")
_AFTER_VAR = Variable(name="after", type="String")


def enum(value: str) -> str:
    """Return an unquoted GraphQL enum literal value."""
    return value


def enum_list(*values: str) -> str:
    """Format GraphQL enum literals as an unquoted list argument value."""
    return "[" + ", ".join(values) + "]"


def _args(mapping: Mapping[str, Any]) -> list[Argument]:
    return [
        Argument(name=name, value=value)
        for name, value in mapping.items()
        if value is not None
    ]


def field(name: str, *fields: _FieldItem, **args: Any) -> Field:
    """Build a GraphQL field with optional arguments and sub-fields."""
    return Field(name=name, arguments=_args(args), fields=list(fields))


def on(type_name: str, *fields: _FieldItem) -> InlineFragment:
    """Build an inline GraphQL type-condition fragment."""
    return InlineFragment(type=type_name, fields=list(fields))


def connection(
    name: str,
    *,
    nodes: Sequence[_FieldItem] = (),
    page_info: Sequence[str] = (),
    typename: bool = False,
    **args: Any,
) -> Field:
    """Build a GitHub Relay-style connection field (`nodes` and/or `pageInfo`)."""
    subfields: list[_FieldItem] = []
    if nodes:
        subfields.append(Field(name="nodes", fields=list(nodes), typename=typename))
    if page_info:
        subfields.append(Field(name="pageInfo", fields=list(page_info)))
    return Field(name=name, arguments=_args(args), fields=subfields)


def latest_commit_rollup(*fields: _FieldItem) -> Field:
    """Build the latest commit `statusCheckRollup` selection."""
    return connection(
        "commits",
        last=1,
        nodes=(field("commit", field("statusCheckRollup", *fields)),),
    )


TIMELINE_SPECS: tuple[tuple[str, InlineFragment], ...] = (
    (
        "PULL_REQUEST_COMMIT",
        on(
            "PullRequestCommit",
            field("commit", "messageHeadline", field("author", "name")),
        ),
    ),
    (
        "PULL_REQUEST_REVIEW",
        on(
            "PullRequestReview",
            "fullDatabaseId",
            "state",
            "body",
            "url",
            field("author", "login"),
        ),
    ),
    (
        "ISSUE_COMMENT",
        on(
            "IssueComment",
            "fullDatabaseId",
            "body",
            "url",
            field("author", "login"),
        ),
    ),
    ("CLOSED_EVENT", on("ClosedEvent", field("actor", "login"))),
    ("REOPENED_EVENT", on("ReopenedEvent", field("actor", "login"))),
    ("MERGED_EVENT", on("MergedEvent", field("actor", "login"))),
)

PR_SNAPSHOT_FRAGMENT = Fragment(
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
        latest_commit_rollup("state"),
    ],
)

TIMELINE_ITEM_FRAGMENT = Fragment(
    name="TimelineItem",
    type="PullRequestTimelineItems",
    fields=[frag for _, frag in TIMELINE_SPECS],
)


def timeline_connection(*, after: Variable, first: int = 100) -> Field:
    """Build the `timelineItems` connection for PR activity polling."""
    return connection(
        "timelineItems",
        first=first,
        after=after,
        itemTypes=enum_list(*(item_type for item_type, _ in TIMELINE_SPECS)),
        typename=True,
        nodes=(TIMELINE_ITEM_FRAGMENT,),
        page_info=("hasNextPage", "endCursor"),
    )


def pull_request_query(
    *fields: _FieldItem,
    owner: Variable,
    name: Variable,
    number: Variable,
    alias: str | None = None,
) -> Query:
    """Build a `repository(owner, name) { pullRequest(number) { ... } }` query."""
    return Query(
        name="repository",
        alias=alias,
        arguments=_args({"owner": owner, "name": name}),
        fields=[field("pullRequest", *fields, number=number)],
    )


def pr_operation(
    name: str,
    *fields: _FieldItem,
    extra_vars: Sequence[Variable] = (),
    fragments: Sequence[Fragment] = (),
) -> str:
    """Render a single-PR GraphQL query operation."""
    return Operation(
        type="query",
        name=name,
        variables=[_OWNER_VAR, _NAME_VAR, _NUMBER_VAR, *extra_vars],
        queries=[
            pull_request_query(
                *fields,
                owner=_OWNER_VAR,
                name=_NAME_VAR,
                number=_NUMBER_VAR,
            )
        ],
        fragments=list(fragments),
    ).render()


VIEWER_LOGIN_QUERY: str = Operation(
    type="query",
    queries=[Query(name="viewer", fields=["login"])],
).render()

VIEWER_PULL_REQUESTS_QUERY: str = Operation(
    type="query",
    name="ViewerPullRequests",
    variables=[_AFTER_VAR],
    queries=[
        Query(
            name="viewer",
            fields=[
                connection(
                    "pullRequests",
                    states=enum("OPEN"),
                    first=100,
                    after=_AFTER_VAR,
                    nodes=(
                        "number",
                        "headRefName",
                        field("repository", "name", field("owner", "login")),
                    ),
                    page_info=("hasNextPage", "endCursor"),
                )
            ],
        )
    ],
).render()

BASELINE_QUERY: str = pr_operation(
    "PullRequest",
    PR_SNAPSHOT_FRAGMENT,
    connection("timelineItems", last=1, page_info=("endCursor",)),
    connection(
        "reviews",
        states=enum_list("PENDING"),
        first=10,
        nodes=("fullDatabaseId",),
    ),
    fragments=(PR_SNAPSHOT_FRAGMENT,),
)

ACTIVITY_QUERY: str = pr_operation(
    "PullRequestEvents",
    PR_SNAPSHOT_FRAGMENT,
    timeline_connection(after=_AFTER_VAR),
    extra_vars=(_AFTER_VAR,),
    fragments=(PR_SNAPSHOT_FRAGMENT, TIMELINE_ITEM_FRAGMENT),
)

FAILED_CHECKS_QUERY: str = pr_operation(
    "PullRequestFailedChecks",
    latest_commit_rollup(
        connection(
            "contexts",
            last=100,
            typename=True,
            nodes=(
                on("CheckRun", "name", "conclusion", "detailsUrl"),
                on("StatusContext", "context", "state", "targetUrl"),
            ),
        )
    ),
)


@functools.lru_cache(maxsize=64)
def _batch_activity_query_text(count: int, first: int) -> str:
    var_defs: list[Variable] = []
    queries: list[Query] = []
    for i in range(count):
        owner_var = Variable(name=f"owner{i}", type="String!")
        name_var = Variable(name=f"name{i}", type="String!")
        number_var = Variable(name=f"number{i}", type="Int!")
        after_var = Variable(name=f"after{i}", type="String")
        var_defs.extend((owner_var, name_var, number_var, after_var))
        queries.append(
            pull_request_query(
                PR_SNAPSHOT_FRAGMENT,
                timeline_connection(after=after_var, first=first),
                owner=owner_var,
                name=name_var,
                number=number_var,
                alias=f"pr{i}",
            )
        )
    return Operation(
        type="query",
        name="PullRequestBatch",
        variables=var_defs,
        queries=queries,
        fragments=[PR_SNAPSHOT_FRAGMENT, TIMELINE_ITEM_FRAGMENT],
    ).render()


def batch_activity_query(
    watches: Sequence[WatchState],
    *,
    first: int = 20,
) -> tuple[str, dict[str, Any]]:
    """Build one aliased GraphQL query covering page 1 for every watch."""
    if not watches:
        raise ValueError("Batch activity query requires at least one watch.")
    variables: dict[str, Any] = {}
    for i, watch in enumerate(watches):
        variables[f"owner{i}"] = watch.pr.owner
        variables[f"name{i}"] = watch.pr.repo
        variables[f"number{i}"] = watch.pr.number
        variables[f"after{i}"] = watch.timeline_cursor
    return _batch_activity_query_text(len(watches), first), variables
