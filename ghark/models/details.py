"""Polymorphic typed activity detail payloads."""

import dataclasses
from typing import Any, ClassVar, Self, override

from .primitives import (
    ActivityKind,
    CheckState,
    Mergeability,
    MergeState,
    ReviewState,
    WakeTrigger,
    bound_body,
    bound_diff_hunk,
    has_agent_signature,
)

__all__ = [
    "ActivityDetail",
    "CheckFailure",
    "ChecksDetail",
    "CommentDetail",
    "CommentEditedDetail",
    "CommitDetail",
    "LabeledDetail",
    "LifecycleDetail",
    "MergeabilityDetail",
    "ReadyForReviewDetail",
    "ReviewDetail",
    "ReviewRequestedDetail",
    "ThreadCommentDetail",
    "TimelineDetail",
]


# --- Check details & typed event payloads -------------------------------------


@dataclasses.dataclass(frozen=True, slots=True)
class CheckFailure:
    name: str
    conclusion: str
    url: str = ""

    def as_dict(self) -> dict[str, str]:
        result = {"name": self.name, "conclusion": self.conclusion}
        if self.url:
            result["url"] = self.url
        return result


@dataclasses.dataclass(frozen=True, slots=True)
class _Detail:
    @property
    def actor(self) -> str:
        return ""

    def bounded(self) -> Self:
        return self

    def is_actionable(self, reviewers: frozenset[str]) -> bool:
        del reviewers
        return False

    def matching_triggers(
        self, *, actionable: bool, reviewers: frozenset[str] = frozenset()
    ) -> frozenset[WakeTrigger]:
        del actionable, reviewers
        return frozenset()

    def summary_text(self) -> str:
        raise NotImplementedError

    def wire_fields(self) -> dict[str, Any]:
        return {}


@dataclasses.dataclass(frozen=True, slots=True)
class CommitDetail(_Detail):
    kind: ClassVar[ActivityKind] = ActivityKind.COMMIT
    headline: str = ""
    actor: str = ""
    details_available: bool = True

    @override
    def summary_text(self) -> str:
        if self.headline.strip():
            return self.headline
        return (
            "New commit"
            if self.details_available
            else "Pull request head changed; commit details unavailable"
        )


class _BodyDetail(_Detail):
    __slots__ = ()
    body: str
    signed: bool

    @override
    def bounded(self) -> Self:
        return dataclasses.replace(
            self,
            body=bound_body(self.body) if self.body.strip() else "",
            signed=self.signed or has_agent_signature(self.body),
        )


@dataclasses.dataclass(frozen=True, slots=True)
class CommentDetail(_BodyDetail):
    kind: ClassVar[ActivityKind] = ActivityKind.COMMENT
    actor: str = ""
    body: str = ""
    signed: bool = False
    comment_id: int | None = None
    url: str = ""

    @override
    def is_actionable(self, reviewers: frozenset[str]) -> bool:
        return _is_reviewer_request(self.actor, self.body, self.signed, reviewers)

    @override
    def matching_triggers(
        self, *, actionable: bool, reviewers: frozenset[str] = frozenset()
    ) -> frozenset[WakeTrigger]:
        del reviewers
        return frozenset({WakeTrigger.REVIEW}) if actionable else frozenset()

    @override
    def summary_text(self) -> str:
        return self.body

    @override
    def wire_fields(self) -> dict[str, Any]:
        return {
            "body": self.body if self.body.strip() else None,
            "comment_id": self.comment_id,
            "comment_url": self.url or None,
        }


@dataclasses.dataclass(frozen=True, slots=True)
class ReviewDetail(_BodyDetail):
    kind: ClassVar[ActivityKind] = ActivityKind.REVIEW
    actor: str = ""
    state: ReviewState = ReviewState.REVIEWED
    body: str = ""
    signed: bool = False
    review_id: int | None = None
    url: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.state, ReviewState):
            raise TypeError("ReviewDetail.state must be a ReviewState.")

    @override
    def is_actionable(self, reviewers: frozenset[str]) -> bool:
        ignored = self.state is ReviewState.DISMISSED or (
            self.state is ReviewState.APPROVED and not self.body.strip()
        )
        return not ignored and _is_reviewer_request(
            self.actor, self.body, self.signed, reviewers
        )

    @override
    def matching_triggers(
        self, *, actionable: bool, reviewers: frozenset[str] = frozenset()
    ) -> frozenset[WakeTrigger]:
        triggers: set[WakeTrigger] = set()
        if actionable:
            triggers.add(WakeTrigger.REVIEW)
        if self.state is ReviewState.APPROVED and _is_reviewer_request(
            self.actor, self.body, self.signed, reviewers
        ):
            triggers.add(WakeTrigger.APPROVED)
        return frozenset(triggers)

    @override
    def summary_text(self) -> str:
        return f"{self.state}: {self.body}" if self.body.strip() else str(self.state)

    @override
    def wire_fields(self) -> dict[str, Any]:
        return {
            "body": self.body if self.body.strip() else None,
            "review_id": self.review_id,
            "comment_url": self.url or None,
            "review_state": self.state,
        }


@dataclasses.dataclass(frozen=True, slots=True)
class ThreadCommentDetail(_BodyDetail):
    kind: ClassVar[ActivityKind] = ActivityKind.THREAD_COMMENT
    comment_id: int
    body: str = ""
    actor: str = ""
    signed: bool = False
    review_id: int | None = None
    in_reply_to_id: int | None = None
    path: str = ""
    line: int | None = None
    diff_hunk: str = ""
    url: str = ""

    def __post_init__(self) -> None:
        if type(self.comment_id) is not int or self.comment_id < 1:
            raise ValueError("Thread comment ID must be positive.")

    def as_edited(self) -> "CommentEditedDetail":
        """Return an edited-comment detail carrying the same thread metadata."""
        return CommentEditedDetail(
            comment_id=self.comment_id,
            body=self.body,
            actor=self.actor,
            signed=self.signed,
            review_id=self.review_id,
            in_reply_to_id=self.in_reply_to_id,
            path=self.path,
            line=self.line,
            diff_hunk=self.diff_hunk,
            url=self.url,
        )

    @override
    def bounded(self) -> Self:
        return dataclasses.replace(
            self,
            body=bound_body(self.body) if self.body.strip() else "",
            signed=self.signed or has_agent_signature(self.body),
            diff_hunk=bound_diff_hunk(self.diff_hunk) if self.diff_hunk else "",
        )

    @override
    def is_actionable(self, reviewers: frozenset[str]) -> bool:
        return _is_reviewer_request(self.actor, self.body, self.signed, reviewers)

    @override
    def matching_triggers(
        self, *, actionable: bool, reviewers: frozenset[str] = frozenset()
    ) -> frozenset[WakeTrigger]:
        del reviewers
        return frozenset({WakeTrigger.REVIEW}) if actionable else frozenset()

    @override
    def summary_text(self) -> str:
        return self.body

    @override
    def wire_fields(self) -> dict[str, Any]:
        return {
            "body": self.body if self.body.strip() else None,
            "comment_id": self.comment_id,
            "in_reply_to_id": self.in_reply_to_id,
            "review_id": self.review_id,
            "path": self.path or None,
            "line": self.line,
            "diff_hunk": self.diff_hunk or None,
            "comment_url": self.url or None,
        }


@dataclasses.dataclass(frozen=True, slots=True)
class CommentEditedDetail(ThreadCommentDetail):
    kind: ClassVar[ActivityKind] = ActivityKind.COMMENT_EDITED

    @override
    def matching_triggers(
        self, *, actionable: bool, reviewers: frozenset[str] = frozenset()
    ) -> frozenset[WakeTrigger]:
        del reviewers
        return frozenset({WakeTrigger.COMMENT_EDITED}) if actionable else frozenset()


@dataclasses.dataclass(frozen=True, slots=True)
class ChecksDetail(_Detail):
    kind: ClassVar[ActivityKind] = ActivityKind.CHECKS
    previous: CheckState
    current: CheckState
    failed_checks: tuple[CheckFailure, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.previous, CheckState) or not isinstance(
            self.current, CheckState
        ):
            raise TypeError("ChecksDetail states must use CheckState.")

    @override
    def matching_triggers(
        self, *, actionable: bool, reviewers: frozenset[str] = frozenset()
    ) -> frozenset[WakeTrigger]:
        del actionable, reviewers
        if self.current in {CheckState.FAILURE, CheckState.ERROR}:
            return frozenset({WakeTrigger.CI_FAILURE})
        if self.current is CheckState.SUCCESS:
            return frozenset({WakeTrigger.CI_SUCCESS})
        return frozenset()

    @override
    def summary_text(self) -> str:
        return f"Checks: {self.previous} → {self.current}"

    @override
    def wire_fields(self) -> dict[str, Any]:
        return {
            "failed_checks": [check.as_dict() for check in self.failed_checks] or None
        }


@dataclasses.dataclass(frozen=True, slots=True)
class MergeabilityDetail(_Detail):
    kind: ClassVar[ActivityKind] = ActivityKind.MERGEABILITY
    mergeable: Mergeability
    merge_state: MergeState

    def __post_init__(self) -> None:
        if not isinstance(self.mergeable, Mergeability) or not isinstance(
            self.merge_state, MergeState
        ):
            raise TypeError(
                "MergeabilityDetail fields must use Mergeability and MergeState."
            )

    @override
    def matching_triggers(
        self, *, actionable: bool, reviewers: frozenset[str] = frozenset()
    ) -> frozenset[WakeTrigger]:
        del actionable, reviewers
        if (
            self.mergeable is Mergeability.CONFLICTING
            or self.merge_state is MergeState.DIRTY
        ):
            return frozenset({WakeTrigger.CONFLICT})
        if self.merge_state is MergeState.BEHIND:
            return frozenset({WakeTrigger.BEHIND})
        return frozenset()

    @override
    def summary_text(self) -> str:
        return f"Merge state: {self.mergeable}, {self.merge_state}"


@dataclasses.dataclass(frozen=True, slots=True)
class LifecycleDetail(_Detail):
    kind: ActivityKind
    actor: str = ""

    def __post_init__(self) -> None:
        if self.kind not in _LIFECYCLE_VERBS:
            raise ValueError(
                "LifecycleDetail.kind must be CLOSED, MERGED, or REOPENED."
            )

    @override
    def matching_triggers(
        self, *, actionable: bool, reviewers: frozenset[str] = frozenset()
    ) -> frozenset[WakeTrigger]:
        del actionable, reviewers
        return frozenset({_LIFECYCLE_TRIGGERS[self.kind]})

    @override
    def summary_text(self) -> str:
        return f"Pull request {_LIFECYCLE_VERBS[self.kind]}"


@dataclasses.dataclass(frozen=True, slots=True)
class ReviewRequestedDetail(_Detail):
    kind: ClassVar[ActivityKind] = ActivityKind.REVIEW_REQUESTED
    actor: str = ""
    requested_reviewer: str = ""

    @override
    def matching_triggers(
        self, *, actionable: bool, reviewers: frozenset[str] = frozenset()
    ) -> frozenset[WakeTrigger]:
        del actionable, reviewers
        return frozenset({WakeTrigger.REVIEW_REQUESTED})

    @override
    def summary_text(self) -> str:
        if self.requested_reviewer:
            return f"Review requested from {self.requested_reviewer}"
        return "Review requested"

    @override
    def wire_fields(self) -> dict[str, Any]:
        return {"requested_reviewer": self.requested_reviewer or None}


@dataclasses.dataclass(frozen=True, slots=True)
class ReadyForReviewDetail(_Detail):
    kind: ClassVar[ActivityKind] = ActivityKind.READY_FOR_REVIEW
    actor: str = ""

    @override
    def matching_triggers(
        self, *, actionable: bool, reviewers: frozenset[str] = frozenset()
    ) -> frozenset[WakeTrigger]:
        del actionable, reviewers
        return frozenset({WakeTrigger.READY_FOR_REVIEW})

    @override
    def summary_text(self) -> str:
        return "Pull request marked ready for review"


@dataclasses.dataclass(frozen=True, slots=True)
class LabeledDetail(_Detail):
    kind: ClassVar[ActivityKind] = ActivityKind.LABELED
    label: str = ""
    actor: str = ""

    @override
    def matching_triggers(
        self, *, actionable: bool, reviewers: frozenset[str] = frozenset()
    ) -> frozenset[WakeTrigger]:
        del actionable, reviewers
        return frozenset({WakeTrigger.LABELED})

    @override
    def summary_text(self) -> str:
        return (
            f"Labeled: {self.label}" if self.label.strip() else "Pull request labeled"
        )

    @override
    def wire_fields(self) -> dict[str, Any]:
        return {"label": self.label or None}


type TimelineDetail = (
    CommitDetail
    | CommentDetail
    | ReviewDetail
    | LifecycleDetail
    | ReviewRequestedDetail
    | ReadyForReviewDetail
    | LabeledDetail
)
type ActivityDetail = (
    CommitDetail
    | CommentDetail
    | ReviewDetail
    | ThreadCommentDetail
    | CommentEditedDetail
    | ChecksDetail
    | MergeabilityDetail
    | LifecycleDetail
    | ReviewRequestedDetail
    | ReadyForReviewDetail
    | LabeledDetail
)


# --- Internal helpers & tables ------------------------------------------------


def _is_reviewer_request(
    actor: str, body: str, signed: bool, reviewers: frozenset[str]
) -> bool:
    return actor.lower() in reviewers and not (signed or has_agent_signature(body))


_LIFECYCLE_VERBS: dict[ActivityKind, str] = {
    ActivityKind.CLOSED: "closed",
    ActivityKind.MERGED: "merged",
    ActivityKind.REOPENED: "reopened",
}
_LIFECYCLE_TRIGGERS: dict[ActivityKind, WakeTrigger] = {
    ActivityKind.CLOSED: WakeTrigger.CLOSED,
    ActivityKind.MERGED: WakeTrigger.MERGED,
    ActivityKind.REOPENED: WakeTrigger.REOPENED,
}
