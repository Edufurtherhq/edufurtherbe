"""Reporting a review, and how the subject sees the reviews about them."""

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.api.schemas.reviews import ReviewBaseRead, ReviewTopicRead
from app.domain.enums import ReviewReportOutcome, ReviewReportReason


class ReviewReportWrite(BaseModel):
    """Asking somebody to look at a review of yourself.

    **A request, never an action.** Filing this hides nothing: the review stays
    on the profile and in the average until an admin upholds the report. Hiding
    on report would be the same power as hiding outright, exercised one
    complaint at a time.
    """

    model_config = ConfigDict(extra="forbid")

    reason: ReviewReportReason
    #: What the admin should know, in the reporter's words. Optional, because
    #: `not_this_session` is checkable without prose and demanding an
    #: explanation for every report is how a queue fills with "see above".
    #:
    #: Bounded so a report cannot carry an essay into a moderation view that
    #: renders it.
    detail: str | None = Field(default=None, max_length=2000)


class ReviewReportRead(BaseModel):
    """A report the caller filed.

    No `resolved_by`: the reporter learns *what* was decided, not which admin
    decided it. Naming the moderator to the person they ruled against invites
    exactly the pressure moderation exists to absorb.
    """

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    reason: ReviewReportReason
    created_at: datetime
    resolved_at: datetime | None = None
    outcome: ReviewReportOutcome | None = None


class OwnReviewRead(ReviewBaseRead):
    """One review about the caller, as its subject sees it.

    **Carries `withdrawn`, which the public list cannot.** A review that has
    gone is absent from the profile — that is the whole point of withdrawal —
    but the subject is the one person who needs to see that it went, and
    `report` says whether that was their doing or the author's.

    The author is a first name and an initial, exactly as on the public page.
    The subject does not get a fuller name than a stranger does.
    """

    model_config = ConfigDict(from_attributes=True)

    #: The session it is about. Null on a migrated review, which had no link,
    #: **and when the reviewer has deleted their account** — the session would
    #: name them.
    session_id: UUID | None = None
    #: Whom it is about — on this list, always the caller.
    reviewed_for: UUID
    #: The `X/5` badge shown beside it — `review_stats.review_value()`.
    session_value: int
    #: True once the review has left the profile, whoever removed it.
    withdrawn: bool
    #: The offering the reviewed session was booked as, exactly as the public
    #: list names it. **Null when nothing records one**: a migrated review has
    #: no session, and a session's `session_type_id` is nullable.
    #: Kept for a deleted reviewer, unlike `session_id`: the offering's name
    #: does not lead to them.
    session_type: ReviewTopicRead | None = None
    #: The caller's own report, if they filed one. Null is "not reported",
    #: which is a different state from reported-and-dismissed.
    report: ReviewReportRead | None = None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> OwnReviewRead:
        """Flat row in, nested model out.

        The join returns the report's columns prefixed rather than nested, and
        `report_id` being null is what says there is no report — a `LEFT JOIN`
        cannot express absence any other way.
        """
        report = (
            ReviewReportRead(
                id=row["report_id"],
                reason=row["report_reason"],
                created_at=row["report_created_at"],
                resolved_at=row["report_resolved_at"],
                outcome=row["report_outcome"],
            )
            if row.get("report_id") is not None
            else None
        )
        return cls(
            **cls.base_of(row),
            session_id=row["session_id"],
            reviewed_for=row["reviewed_for"],
            session_value=row["session_value"],
            withdrawn=row["withdrawn"],
            session_type=ReviewTopicRead.from_row(row),
            report=report,
        )


class ReportDecisionWrite(BaseModel):
    """An admin's ruling on a report.

    No free-text note. A moderator's reasoning is either shown to the reporter —
    which is a product decision nobody has taken — or it is a private field that
    accumulates opinions about named users with no retention rule. The outcome
    is the record.
    """

    model_config = ConfigDict(extra="forbid")

    outcome: ReviewReportOutcome


class ModeratedReportRead(BaseModel):
    """A report as a moderator sees it — including the reporter's own words."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    reason: ReviewReportReason
    #: What the reporter wrote. Absent from every other read model: it is
    #: addressed to whoever adjudicates and to nobody else.
    detail: str | None = None
    created_at: datetime
    resolved_at: datetime | None = None
    outcome: ReviewReportOutcome | None = None


class ModeratedReviewRead(ReviewBaseRead):
    """One review in the moderation queue.

    **Carries `private_review`, which no other read model does.** That field is
    feedback about the *platform* and the mentor never sees it — but a moderator
    judging whether a review is abusive is judging the whole submission, and a
    complaint about text they cannot read is unanswerable.
    """

    model_config = ConfigDict(from_attributes=True)

    private_review: str | None = None
    session_value: int
    subject_id: UUID
    withdrawn: bool
    report: ModeratedReportRead | None = None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> ModeratedReviewRead:
        report = (
            ModeratedReportRead(
                id=row["report_id"],
                reason=row["report_reason"],
                detail=row["report_detail"],
                created_at=row["report_created_at"],
                resolved_at=row["report_resolved_at"],
                outcome=row["report_outcome"],
            )
            if row.get("report_id") is not None
            else None
        )
        return cls(
            **cls.base_of(row),
            private_review=row.get("private_review"),
            session_value=row["session_value"],
            subject_id=row["reviewed_for"],
            withdrawn=row["withdrawn"],
            report=report,
        )
