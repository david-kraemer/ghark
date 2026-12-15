"""Static GitHub GraphQL queries and aliased batch query builder."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from graphql import print_ast
from graphql.language.ast import (
    ArgumentNode,
    BooleanValueNode,
    DocumentNode,
    EnumValueNode,
    FieldNode,
    FragmentDefinitionNode,
    FragmentSpreadNode,
    InlineFragmentNode,
    IntValueNode,
    ListValueNode,
    NamedTypeNode,
    NameNode,
    NonNullTypeNode,
    OperationDefinitionNode,
    OperationType,
    SelectionNode,
    SelectionSetNode,
    StringValueNode,
    ValueNode,
    VariableDefinitionNode,
    VariableNode,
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


class _BatchWatch(Protocol):
    @property
    def pr(self) -> PullRequestRef: ...
    @property
    def cursors(self) -> WatchCursors: ...


# --- GraphQL AST builder helpers ----------------------------------------------


@dataclass(frozen=True, slots=True)
class _Var:
    name: str


@dataclass(frozen=True, slots=True)
class _Enum:
    value: str


type _ArgValue = _Var | _Enum | bool | int | str | Sequence[_ArgValue]
type _Selection = str | SelectionNode


def _name(value: str) -> NameNode:
    return NameNode(value=value)


def _value(raw: _ArgValue) -> ValueNode:
    match raw:
        case _Var(name):
            return VariableNode(name=_name(name))
        case _Enum(value):
            return EnumValueNode(value=value)
        case bool():
            return BooleanValueNode(value=raw)
        case int():
            return IntValueNode(value=str(raw))
        case str():
            return StringValueNode(value=raw)
        case Sequence():
            return ListValueNode(values=tuple(_value(item) for item in raw))
        case _:
            raise TypeError(f"Unsupported GraphQL argument value: {raw!r}")


def _selection_set(selections: Sequence[_Selection]) -> SelectionSetNode:
    return SelectionSetNode(
        selections=tuple(
            FieldNode(name=_name(item)) if isinstance(item, str) else item
            for item in selections
        )
    )


def _field(
    name: str,
    *selections: _Selection,
    alias: str | None = None,
    args: Mapping[str, _ArgValue] | None = None,
) -> FieldNode:
    arguments = (
        tuple(ArgumentNode(name=_name(k), value=_value(v)) for k, v in args.items())
        if args
        else ()
    )
    return FieldNode(
        name=_name(name),
        alias=_name(alias) if alias is not None else None,
        arguments=arguments,
        selection_set=_selection_set(selections) if selections else None,
    )


def _connection(
    name: str,
    *,
    args: Mapping[str, _ArgValue] | None = None,
    nodes: Sequence[_Selection] = (),
    page_info: Sequence[str] = (),
) -> FieldNode:
    children: list[_Selection] = []
    if nodes:
        children.append(_field("nodes", *nodes))
    if page_info:
        children.append(_field("pageInfo", *page_info))
    return _field(name, *children, args=args)


def _inline(type_name: str, *selections: _Selection) -> InlineFragmentNode:
    return InlineFragmentNode(
        type_condition=NamedTypeNode(name=_name(type_name)),
        selection_set=_selection_set(selections),
    )


def _fragment(name: str, on: str, *selections: _Selection) -> FragmentDefinitionNode:
    return FragmentDefinitionNode(
        name=_name(name),
        type_condition=NamedTypeNode(name=_name(on)),
        selection_set=_selection_set(selections),
    )


def _spread(fragment: FragmentDefinitionNode) -> FragmentSpreadNode:
    return FragmentSpreadNode(name=fragment.name)


def _inline_typename(fragment: InlineFragmentNode) -> str:
    if fragment.type_condition is None:
        raise ValueError("Inline fragment must specify a type condition.")
    return fragment.type_condition.name.value


def _var_def(
    name: str, type_name: str, *, required: bool = True
) -> VariableDefinitionNode:
    gql_type: NamedTypeNode | NonNullTypeNode = NamedTypeNode(name=_name(type_name))
    if required:
        gql_type = NonNullTypeNode(type=gql_type)
    return VariableDefinitionNode(
        variable=VariableNode(name=_name(name)),
        type=gql_type,
    )


def _query(
    name: str | None,
    *selections: _Selection,
    variables: Sequence[VariableDefinitionNode] = (),
    fragments: Sequence[FragmentDefinitionNode] = (),
) -> DocumentNode:
    operation = OperationDefinitionNode(
        operation=OperationType.QUERY,
        name=_name(name) if name is not None else None,
        variable_definitions=tuple(variables),
        selection_set=_selection_set(selections),
    )
    return DocumentNode(definitions=(*fragments, operation))


# --- Shared domain selection builders -----------------------------------------


def _actor_event(type_name: str, *extra: _Selection) -> InlineFragmentNode:
    return _inline(type_name, "createdAt", _field("actor", "login"), *extra)


def _latest_commit_rollup(*selections: _Selection) -> FieldNode:
    return _connection(
        "commits",
        args={"last": 1},
        nodes=(_field("commit", _field("statusCheckRollup", *selections)),),
    )


def _pr_var_defs(
    suffix: str = "", *, include_after: bool = False
) -> tuple[VariableDefinitionNode, ...]:
    defs = [
        _var_def(f"owner{suffix}", "String"),
        _var_def(f"name{suffix}", "String"),
        _var_def(f"number{suffix}", "Int"),
    ]
    if include_after:
        defs.append(_var_def(f"after{suffix}", "String", required=False))
    return tuple(defs)


def _repo_pr_field(
    *pr_selections: _Selection,
    alias: str | None = None,
    suffix: str = "",
) -> FieldNode:
    return _field(
        "repository",
        _field(
            "pullRequest",
            *pr_selections,
            args={"number": _Var(f"number{suffix}")},
        ),
        alias=alias,
        args={"owner": _Var(f"owner{suffix}"), "name": _Var(f"name{suffix}")},
    )


def _pr_activity_field(
    *, first: int, alias: str | None = None, suffix: str = ""
) -> FieldNode:
    return _repo_pr_field(
        _spread(_PR_SNAPSHOT_FRAGMENT_NODE),
        _connection(
            "timelineItems",
            args={
                "first": first,
                "after": _Var(f"after{suffix}"),
                "itemTypes": _TIMELINE_ITEM_TYPES,
            },
            nodes=("__typename", _spread(_TIMELINE_ITEM_FRAGMENT_NODE)),
            page_info=("hasNextPage", "endCursor"),
        ),
        alias=alias,
        suffix=suffix,
    )


# --- Fragments & timeline specs -----------------------------------------------

_TIMELINE_SPECS: tuple[tuple[str, InlineFragmentNode], ...] = (
    (
        "PULL_REQUEST_COMMIT",
        _inline(
            "PullRequestCommit",
            _field(
                "commit",
                "messageHeadline",
                "committedDate",
                _field("author", "name"),
            ),
        ),
    ),
    (
        "PULL_REQUEST_REVIEW",
        _inline(
            "PullRequestReview",
            "fullDatabaseId",
            "state",
            "body",
            "url",
            "submittedAt",
            "createdAt",
            _field("author", "login"),
        ),
    ),
    (
        "ISSUE_COMMENT",
        _inline(
            "IssueComment",
            "fullDatabaseId",
            "body",
            "url",
            "createdAt",
            _field("author", "login"),
        ),
    ),
    ("CLOSED_EVENT", _actor_event("ClosedEvent")),
    ("REOPENED_EVENT", _actor_event("ReopenedEvent")),
    ("MERGED_EVENT", _actor_event("MergedEvent")),
    (
        "REVIEW_REQUESTED_EVENT",
        _actor_event(
            "ReviewRequestedEvent",
            _field(
                "requestedReviewer",
                _inline("User", "login"),
                _inline("Team", "name"),
                _inline("Bot", "login"),
                _inline("Mannequin", "login"),
            ),
        ),
    ),
    ("READY_FOR_REVIEW_EVENT", _actor_event("ReadyForReviewEvent")),
    ("LABELED_EVENT", _actor_event("LabeledEvent", _field("label", "name"))),
)

_TIMELINE_ITEM_TYPES: tuple[_Enum, ...] = tuple(
    _Enum(item_type) for item_type, _ in _TIMELINE_SPECS
)

_TIMELINE_SPEC_PAIRS: tuple[tuple[str, str], ...] = tuple(
    (item_type, _inline_typename(fragment)) for item_type, fragment in _TIMELINE_SPECS
)

_TIMELINE_ITEM_FRAGMENT_NODE = _fragment(
    "TimelineItem",
    "PullRequestTimelineItems",
    *(fragment for _, fragment in _TIMELINE_SPECS),
)

_TIMELINE_ITEM_FRAGMENT = print_ast(_TIMELINE_ITEM_FRAGMENT_NODE)

_PR_SNAPSHOT_FRAGMENT_NODE = _fragment(
    "PullRequestSnapshot",
    "PullRequest",
    "url",
    "title",
    "state",
    "merged",
    "mergeable",
    "mergeStateStatus",
    "headRefOid",
    "updatedAt",
    _latest_commit_rollup("state"),
)


# --- Static query documents ---------------------------------------------------

_VIEWER_LOGIN_QUERY = print_ast(_query("ViewerLogin", _field("viewer", "login")))

_VIEWER_PULL_REQUESTS_QUERY = print_ast(
    _query(
        "ViewerPullRequests",
        _field(
            "viewer",
            _connection(
                "pullRequests",
                args={
                    "states": _Enum("OPEN"),
                    "first": 100,
                    "after": _Var("after"),
                },
                nodes=(
                    "number",
                    "headRefName",
                    _field("repository", "name", _field("owner", "login")),
                ),
                page_info=("hasNextPage", "endCursor"),
            ),
        ),
        variables=(_var_def("after", "String", required=False),),
    )
)

_BASELINE_QUERY = print_ast(
    _query(
        "PullRequest",
        _repo_pr_field(
            _spread(_PR_SNAPSHOT_FRAGMENT_NODE),
            _connection("timelineItems", args={"last": 1}, page_info=("endCursor",)),
            _connection(
                "reviews",
                args={"states": (_Enum("PENDING"),), "first": 10},
                nodes=("fullDatabaseId",),
            ),
        ),
        variables=_pr_var_defs(),
        fragments=(_PR_SNAPSHOT_FRAGMENT_NODE,),
    )
)

_ACTIVITY_QUERY = print_ast(
    _query(
        "PullRequestEvents",
        _pr_activity_field(first=100),
        variables=_pr_var_defs(include_after=True),
        fragments=(_PR_SNAPSHOT_FRAGMENT_NODE, _TIMELINE_ITEM_FRAGMENT_NODE),
    )
)

_FAILED_CHECKS_QUERY = print_ast(
    _query(
        "PullRequestFailedChecks",
        _repo_pr_field(
            _latest_commit_rollup(
                _connection(
                    "contexts",
                    args={"last": 100},
                    nodes=(
                        "__typename",
                        _inline(
                            "CheckRun",
                            "name",
                            "status",
                            "conclusion",
                            "detailsUrl",
                        ),
                        _inline(
                            "StatusContext",
                            "context",
                            "state",
                            "targetUrl",
                        ),
                    ),
                )
            )
        ),
        variables=_pr_var_defs(),
    )
)


# --- Public API ---------------------------------------------------------------


def gql_viewer_login() -> str:
    return _VIEWER_LOGIN_QUERY


def gql_viewer_pull_requests() -> str:
    return _VIEWER_PULL_REQUESTS_QUERY


def gql_baseline() -> str:
    return _BASELINE_QUERY


def gql_activity() -> str:
    return _ACTIVITY_QUERY


def gql_failed_checks() -> str:
    return _FAILED_CHECKS_QUERY


def gql_timeline_item() -> str:
    return _TIMELINE_ITEM_FRAGMENT


def gql_timeline_specs() -> tuple[tuple[str, str], ...]:
    """Return ``(GraphQL itemType enum, GraphQL __typename)`` pairs."""
    return _TIMELINE_SPEC_PAIRS


def gql_batch_activity(
    watches: Sequence[_BatchWatch],
    *,
    first: int = 20,
) -> tuple[str, dict[str, Any]]:
    """Build one aliased GraphQL query covering page 1 for every watch."""
    if not watches:
        raise ValueError("Batch activity query requires at least one watch.")
    variables: dict[str, Any] = {}
    var_defs: list[VariableDefinitionNode] = []
    selections: list[FieldNode] = []
    for i, watch in enumerate(watches):
        suffix = str(i)
        variables[f"owner{suffix}"] = watch.pr.owner
        variables[f"name{suffix}"] = watch.pr.repo
        variables[f"number{suffix}"] = watch.pr.number
        variables[f"after{suffix}"] = watch.cursors.timeline
        var_defs.extend(_pr_var_defs(suffix, include_after=True))
        selections.append(
            _pr_activity_field(first=first, alias=f"pr{suffix}", suffix=suffix)
        )
    document = _query(
        "PullRequestBatch",
        *selections,
        variables=var_defs,
        fragments=(_PR_SNAPSHOT_FRAGMENT_NODE, _TIMELINE_ITEM_FRAGMENT_NODE),
    )
    # Cap indentation depth (graphql-core >= 3.3.2) to avoid wrapping each watch's
    # nested itemTypes list across ~11 indented lines and keep batch payloads compact.
    return print_ast(document, max_indent_depth=2), variables
