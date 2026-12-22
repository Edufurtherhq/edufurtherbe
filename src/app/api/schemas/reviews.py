"""The review contract: three-point answers in, three-point answers out.

**The wire speaks words, the column stores numbers.** A client sends
`"great"` and the row holds `3`. That split is settled decision #100's
reasoning applied at the only layer where it does not cost anything: the display
has to *average* these, so text in the column would move the mapping into every
query — but a magic `3` on the wire is a number whose meaning lives in a
document rather than in the payload.

**No `reviewed_for`.** The mentor is read from the session inside the write.
Accepting it would let a request carry two answers to "who is this about" with
no rule for which wins, and would let a caller aim a review at somebody who
never mentored them. Same reasoning `SessionBookingWrite` gives for refusing
`mentor_id`.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.api.schemas.common import Normalised, ServiceOfferingRead, SessionTypeRefRead
from app.domain.reviews import (
    MENTOR_RATINGS,
    OVERALL_SCALE,
    RECOMMEND_SCALE,
    REVIEW_UPDATE_AGE,
    REVIEW_UPDATE_SESSIONS,
    VALUABLE_SCALE,
    MentorRating,
    from_ordinal,
    to_ordinal,
)

#: Unpacked once so the bounds below read as numbers rather than as subscripts,
#: and still come from the single declaration in `domain/reviews.py`.
VALUABLE_MIN, VALUABLE_MAX = VALUABLE_SCALE
OVERALL_MIN, OVERALL_MAX = OVERALL_SCALE
RECOMMEND_MIN, RECOMMEND_MAX = RECOMMEND_SCALE

#: The longest a free-text answer may be. Generous — a review is prose somebody
#: took trouble over — and present because an unbounded `text` column is a body
#: nobody sized, which the request-size middleware would refuse far less
#: helpfully than a field error naming the field.
MAX_REVIEW_LENGTH = 4000


class ReviewWrite(Normalised):
    """What a mentee sends to review one completed session.

    Every field is required except the last, which is what the form asks: steps
    1 and 2 will not advance until they are answered, and step 3 says
    "(optional)" in its own label.
    """

    session_id: UUID = Field(
        description=(
            "Which completed session this is about. The mentor follows from it.\n\n"
            "**Always supplied, by both paths.** A review request links straight "
            "to the session, and the profile's Reviews tab resolves it from "
            "`GET /me/reviewable-sessions` — silently when one session is "
            "eligible, by asking when more than one is."
        )
    )

    overall_rating: int = Field(
        ge=OVERALL_MIN,
        le=OVERALL_MAX,
        description=(
            "\"Your rating\" — step 1's stars, `1..5`. **What a mentor's "
            "session value is built from** once they have five of them; see "
            "`ReviewSummaryRead.session_value`."
        ),
    )

    communication_rating: MentorRating = Field(
        description="How clearly the mentor communicated their ideas and advice."
    )
    knowledge_rating: MentorRating = Field(
        description="How knowledgeable the mentor was on the topics discussed."
    )
    practicality_rating: MentorRating = Field(description="How practical the suggestions were.")
    support_rating: MentorRating = Field(
        description="How supported the mentee felt during the session."
    )

    valuable_rating: int = Field(
        ge=VALUABLE_MIN,
        le=VALUABLE_MAX,
        description=(
            "How much the session moved the mentee's grad school applications "
            "forward. `1` is *not valuable at all*, `5` is *extremely "
            "valuable*. Stands in for `overall_rating` on reviews written before "
            "it existed."
        ),
    )
    nps_recommend_score: int = Field(
        ge=RECOMMEND_MIN,
        le=RECOMMEND_MAX,
        description=(
            "How likely the mentee is to recommend this mentor, `1` to `10`. "
            "**There is no `0`** — the control renders ten buttons starting at "
            "one, so nothing can produce one."
        ),
    )

    public_review: str = Field(
        min_length=1,
        max_length=MAX_REVIEW_LENGTH,
        description="Shown on the mentor's profile, attributed to the mentee. Required.",
    )
    private_review: str | None = Field(
        default=None,
        max_length=MAX_REVIEW_LENGTH,
        description=(
            "How the *platform* could have been better. Optional, and **never "
            "published** — it is not about the mentor and they never see it."
        ),
    )

    def to_columns(self) -> dict[str, Any]:
        """The row this request becomes, with each word turned back into its point."""
        values: dict[str, Any] = {
            "session_id": self.session_id,
            "overall_rating": self.overall_rating,
            "valuable_rating": self.valuable_rating,
            "nps_recommend_score": self.nps_recommend_score,
            "public_review": self.public_review,
            "private_review": self.private_review,
        }
        for column in MENTOR_RATINGS:
            values[column] = to_ordinal(getattr(self, column))
        return values


#: The fields an edit may *omit* but may not *empty*. Every one of them is
#: `NOT NULL` on the table, so a `null` reaching the `UPDATE` is a
#: `NotNullViolationError` — which is not an `AppError`, so it leaves as a `500`
#: for a request the product has a clean `422` to give.
#:
#: `private_review` is deliberately absent: it is the one genuinely nullable
#: column, and clearing it is what the route means by "sending null clears it".
#:
#: `overall_rating` is nullable in the column — for reviews older than it — but
#: not for a review that has one: an edit takes the stars off nothing.
NOT_NULLABLE = frozenset(
    {*MENTOR_RATINGS, "overall_rating", "valuable_rating", "nps_recommend_score", "public_review"}
)


class ReviewEdit(Normalised):
    """A correction inside the ten-minute compose window. Every field optional.

    **`session_id` is absent, and that is the point.** Editing it would move the
    review to a different session and step around every eligibility clause —
    write a review of a session you may review, then repoint it at one you may
    not. The window is for fixing a typo, not for changing what was reviewed.
    """

    overall_rating: int | None = Field(default=None, ge=OVERALL_MIN, le=OVERALL_MAX)
    communication_rating: MentorRating | None = None
    knowledge_rating: MentorRating | None = None
    practicality_rating: MentorRating | None = None
    support_rating: MentorRating | None = None
    valuable_rating: int | None = Field(default=None, ge=VALUABLE_MIN, le=VALUABLE_MAX)
    nps_recommend_score: int | None = Field(default=None, ge=RECOMMEND_MIN, le=RECOMMEND_MAX)
    public_review: str | None = Field(default=None, min_length=1, max_length=MAX_REVIEW_LENGTH)
    private_review: str | None = Field(default=None, max_length=MAX_REVIEW_LENGTH)

    @model_validator(mode="after")
    def _no_emptied_columns(self) -> ReviewEdit:
        """Refuse an explicit `null` where the column cannot hold one.

        **Absent and null are different things here**, which is why the types
        stay `| None`: not sending a field leaves it alone, and `exclude_unset`
        is what tells the two apart. What this refuses is the *sent* null.

        `"   "` arrives here as `None` too — `Normalised` trims it and turns an
        emptied string into null before validation, and `min_length` guards only
        the `str` branch of `str | None`. So whitespace and an explicit null are
        one case, and they get one answer.
        """
        emptied = sorted(
            field for field in self.model_fields_set & NOT_NULLABLE if getattr(self, field) is None
        )
        if emptied:
            message = f"these fields may be omitted but not emptied: {', '.join(emptied)}"
            raise ValueError(message)
        return self

    def to_columns(self) -> dict[str, Any]:
        """Only what was actually sent.

        ``exclude_unset`` rather than dropping ``None``s: `private_review` is
        genuinely nullable, so *sent as null* means "clear it" and *not sent*
        means "leave it". Collapsing the two would make the optional field the
        one field an edit could never remove.
        """
        sent = self.model_dump(exclude_unset=True)
        return {
            column: (to_ordinal(value) if column in MENTOR_RATINGS and value is not None else value)
            for column, value in sent.items()
        }


class ReviewRead(BaseModel):
    """One review, as its author writes and corrects it.

    ``private_review`` is **absent from this model deliberately**, not merely
    unset: it is feedback about the platform, and a read model that carries it is
    one refactor away from rendering it on a profile. The author's own `GET`
    carries it, on `AuthoredReviewRead`.
    """

    id: UUID
    session_id: UUID | None
    reviewed_for: UUID

    #: Step 1's stars. **Null on a review written before they existed.**
    overall_rating: int | None = None
    communication_rating: MentorRating
    knowledge_rating: MentorRating
    practicality_rating: MentorRating
    support_rating: MentorRating
    valuable_rating: int
    nps_recommend_score: int
    public_review: str

    created_at: datetime
    updated_at: datetime
    editable_until: datetime | None = Field(
        description=(
            'When the edit window shuts, UTC — render "you can edit it until '
            '…" from this rather than from a fixed length, which is configured '
            "per environment. **Null once it has shut**, exactly when `PATCH` "
            "starts answering `409`."
        ),
    )

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> Self:
        """Each stored point turned back into the word the mentee chose."""
        values = dict(row)
        for column in MENTOR_RATINGS:
            values[column] = from_ordinal(int(values[column]))
        return cls.model_validate(values)


class AuthoredReviewRead(ReviewRead):
    """The whole review, **for its author only** — what `GET /reviews/{id}`
    returns, so an edit started after a reload can pre-fill every step.

    `private_review` is the author's own text; the scope that serves it is the
    query (`reviewed_by` is the caller), as on every review path.
    """

    private_review: str | None = None


class AuthoredReviewSummaryRead(BaseModel):
    """One review you wrote, as `GET /me/authored-reviews` lists it — enough
    to find it again and to know whether it can still be corrected.
    `GET /reviews/{id}` has the rest, including `private_review`."""

    id: UUID
    created_at: datetime
    editable_until: datetime | None = Field(
        description="As on `ReviewRead`: when the edit window shuts, null once it has."
    )
    session_id: UUID | None
    reviewed_for: UUID
    #: Null on a review written before the stars existed.
    overall_rating: int | None = None
    public_review: str


class MentorRelationshipRead(BaseModel):
    """Your history, as a mentee, with one mentor — what a profile's review
    prompts are built from."""

    completed_sessions_with_mentor: int = Field(
        description=(
            "Sessions with this mentor that happened — the same rule as "
            "`mentee_completed_sessions` on `/me`. Zero means *you can review "
            "after your first session*."
        )
    )
    last_reviewed_at: datetime | None = Field(
        default=None,
        description=(
            "When you last reviewed this mentor. Withdrawn reviews are left out, "
            "as they are from the mentor's public figures. Null when you never "
            "have."
        ),
    )
    review_due: bool = Field(
        description=(
            "Whether `/me/reviewable-sessions?mentor_id=` lists anything right "
            "now — the same query, asked for existence, so the prompt and the "
            "list never disagree."
        )
    )
    review_update_due: bool = Field(
        description=(
            "Whether to ask you to update your review of this mentor, by writing "
            "a new one (reviews are not edited after the edit window): your "
            "latest review (as `last_reviewed_at`) is at least "
            f"{REVIEW_UPDATE_AGE.days} days old, you have completed "
            f"{REVIEW_UPDATE_SESSIONS} or more sessions with them that started "
            "after it, and `review_due` is true. So it implies `review_due`, and "
            "is false when you have never reviewed them."
        )
    )


class ReviewableSessionRead(BaseModel):
    """A session this mentee may review right now.

    What the profile's Reviews tab needs to decide whether to ask. Empty means
    there is nothing to review; one means write straight away; more than one
    means show the choice.
    """

    session_id: UUID
    mentor_id: UUID
    starts_at: datetime
    session_type_id: UUID | None = Field(
        default=None,
        description="Null on a migrated session, which predates offerings.",
    )
    session_type_name: str | None = Field(
        default=None, description="What the mentee booked, for a picker to label the row."
    )


class RatingAggregate(BaseModel):
    """One of the four mentor questions, averaged.

    **Both the ordinal mean and the percentage**, derived server-side and pinned
    to each other by a test. Publishing only the average puts the mapping in
    every client that renders it — the second copy of one rule that
    non-negotiable #8 calls a defect. Publishing only the percentage throws away
    the ordinal a future display might want.

    Null rather than zero over no reviews: zero percent says *rated badly* where
    null says *nobody has rated them*, which is the distinction
    `attendance_rate` already draws.
    """

    average: float | None = Field(
        default=None, description="Mean of the three-point scale, to two places."
    )
    percent: int | None = Field(
        default=None, description="`round(100 * average / 3)`, computed in SQL."
    )

    @classmethod
    def of(cls, row: dict[str, Any], rating: str) -> RatingAggregate:
        average = row[f"{rating}_average"]
        percent = row[f"{rating}_percent"]
        return cls(
            average=None if average is None else float(average),
            percent=None if percent is None else int(percent),
        )


class ReviewOfferingCountRead(ServiceOfferingRead):
    """One service offering a mentor's reviews were about, and how many."""

    count: int = Field(
        ge=1,
        description=(
            "How many published reviews were about this offering: the total "
            "`/mentors/{handle}/reviews?offering=<slug>` pages through. A review "
            "about several offerings counts once under each, so these can add up "
            "to more than `count`."
        ),
    )


class ReviewSummaryRead(BaseModel):
    """What a mentor's reviews add up to, as the profile renders it.

    Mirrors the screen: a total, a recommendation figure, a session value out of
    five, and the four questions as percentages.

    **The four fields are named for `MENTOR_RATINGS` and pinned to it.** Pydantic
    ignores unknown keys by default, so a fifth question — which the column, the
    `CHECK` and `profile_summary` would all pick up on their own — would be
    averaged in SQL and then dropped here in silence.
    `test_the_summary_publishes_every_rating_the_database_averages` is what turns
    that into a failure.
    """

    model_config = ConfigDict(extra="forbid")

    #: **Never null** — a count over no rows is nought, and a nullable count
    #: makes every client write the same coalesce while leaving "no data" and
    #: "none yet" indistinguishable. The same call `completed_sessions` makes.
    count: int = 0
    #: The figure shown as `X/5`, `1..5`, and the one the discovery card carries.
    #: From five published overall ratings on, their mean; below that, the mean
    #: over every review of its `overall_rating`, or its `valuable_rating` when
    #: it has none. Null with no reviews.
    session_value: float | None = None
    #: The **mean** recommend score (1-10) as a percentage of ten: 90 is "an
    #: average of 9/10", not "9 in 10 would recommend" — that is the next field.
    recommended_percent: int | None = None
    #: **How many in ten reviewers would recommend** this mentor: the share of
    #: published reviews scoring 8 or more out of 10 (#194), rounded to a whole
    #: number, 0-10. `null` with no reviews. "9 in 10 mentees would recommend".
    would_recommend_in_10: int | None = None

    #: **Named exactly as `ReviewRead` names them**, and as the columns do. One
    #: API spelling the same four questions two ways — `communication_rating` on a
    #: review, `communication` on the summary — puts the mapping between them in
    #: every client that reads both, which is the argument `RatingAggregate` makes
    #: for publishing `percent` beside `average`, applied against itself.
    communication_rating: RatingAggregate = Field(default_factory=RatingAggregate)
    knowledge_rating: RatingAggregate = Field(default_factory=RatingAggregate)
    practicality_rating: RatingAggregate = Field(default_factory=RatingAggregate)
    support_rating: RatingAggregate = Field(default_factory=RatingAggregate)
    review_topics: list[ReviewOfferingCountRead] = Field(
        default_factory=list,
        description=(
            "The service offerings this mentor's reviews were about, each with its "
            "review count, most reviewed first, then by name. Only offerings with "
            "at least one review, and only ones the platform still offers. A "
            "migrated review was about no offering and is in no topic. Pass a "
            "`slug` as `?offering=` on `/mentors/{handle}/reviews` to list them."
        ),
    )

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> ReviewSummaryRead:
        value = row["session_value"]
        recommended = row["recommended_percent"]
        return cls(
            count=int(row["review_count"] or 0),
            session_value=None if value is None else float(value),
            recommended_percent=None if recommended is None else int(recommended),
            would_recommend_in_10=(
                None if row["would_recommend_in_10"] is None else int(row["would_recommend_in_10"])
            ),
            **{rating: RatingAggregate.of(row, rating) for rating in MENTOR_RATINGS},
            review_topics=[ReviewOfferingCountRead(**topic) for topic in row["review_topics"]],
        )


class ReviewTopicRead(SessionTypeRefRead):
    """Which of the mentor's offerings a review was about.

    The shared `{id, name}`; only the id's description is the review's own.
    """

    id: UUID = Field(description="Pass as `?session_type=` to list only these reviews.")

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> ReviewTopicRead | None:
        """From `review_topics.topic_columns()`; the one reading of its labels."""
        return cls.of(row["session_type_id"], row["session_type_name"])


class ReviewBaseRead(BaseModel):
    """What every read of a review shares: its words and its byline. Never
    published on its own; the public list (`MentorReviewRead`), the subject's
    (`OwnReviewRead`) and the moderator's (`ModeratedReviewRead`) extend it.

    **The byline is a first name and an initial**, never a surname, on every
    one of them.
    """

    id: UUID
    created_at: datetime
    public_review: str
    author_first_name: str | None = None
    author_last_initial: str | None = None
    author_institution: str | None = None
    #: The reviewer has deleted their account (#212). The review stays — it was
    #: earned, and it is in `reviews.count` — but every `author_*` field is
    #: null. Label it ("Deleted user") rather than rendering an empty byline.
    author_deleted: bool = False

    @staticmethod
    def base_of(row: dict[str, Any]) -> dict[str, Any]:
        """The shared fields from a row selected with `review_authors`' columns."""
        return {
            "id": row["id"],
            "created_at": row["created_at"],
            "public_review": row["public_review"],
            "author_first_name": row.get("author_first_name"),
            "author_last_initial": row.get("author_last_initial"),
            "author_institution": row.get("author_institution"),
            "author_deleted": bool(row.get("author_deleted")),
        }


class MentorReviewRead(ReviewBaseRead):
    """One review on a mentor's public profile.

    **The author is a first name and an initial**, never a surname — the
    attribution the product chose, and the surname is not selected at all rather
    than dropped here. **None of it** for a reviewer who has deleted their
    account: `author_deleted` is true and the review stays.

    `private_review` is absent, as it is from every read model: it is feedback
    about the platform and the mentor never sees it.
    """

    #: This review's own stars. **Null on a review written before they existed.**
    overall_rating: int | None = None
    #: The `X/5` badge beside this review: its `overall_rating`, or its
    #: `valuable_rating` when it has none — `review_stats.review_value()`.
    session_value: int
    #: The offering the reviewed session was booked as. **Null for a migrated
    #: review**: the legacy review had no link to a session, so nothing records
    #: what it was about.
    session_type: ReviewTopicRead | None = None
    service_offerings: list[ServiceOfferingRead] = Field(
        default_factory=list,
        description=(
            "The kinds of help the reviewed session was booked for: the service "
            "offerings of its `session_type`, in the mentor's order. Empty for a "
            "migrated review and for a session type with no service offering; an "
            "offering the platform has retired is left out. Pass a "
            "`slug` as `?offering=` to list only reviews about it."
        ),
    )

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> MentorReviewRead:
        return cls(
            **cls.base_of(row),
            overall_rating=row["overall_rating"],
            session_value=int(row["session_value"]),
            session_type=ReviewTopicRead.from_row(row),
            service_offerings=[ServiceOfferingRead(**o) for o in row["service_offerings"]],
        )
