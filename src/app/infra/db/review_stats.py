"""What a mentor's reviews add up to, derived every time they are asked.

**Nothing here is stored, and D56 is why**: *"counts and ratios are derived at
query time, never stored — no cached totals, no denormalised counters, no
percentage columns."* The same rule `session_stats` follows, for the same
reason: an average is a property of the *set*, so anything that adds, edits or
withdraws a sibling invalidates a stored copy.

ONE PREDICATE, TWO QUESTIONS
============================
The discovery card shows a review count and a session value; the profile shows
those plus four percentages and a recommendation figure. They are the same
numbers about the same mentor from the same rows, so there is one
`review_summary()` and each caller takes what it needs — the shape
`session_stats.delivered()` established when the card and the profile both
needed "what counts as delivered".

It takes its mentor as a parameter because the two callers identify them
differently: the card correlates against a column inside a paged query, the
profile passes a resolved id.

**A lateral rather than one scalar subquery per figure.** `completed_sessions()`
is a scalar subquery because it is *one* value; `top_qualification()` is a
lateral because it is three columns from the same rows. This is six from the
same rows, so it is the second shape — and the difference is real work: six
scalar subqueries would scan the same index six times per card.

WHAT AN EMPTY ANSWER LOOKS LIKE, AND WHY IT IS NOT ONE ANSWER
=============================================================
`review_count` is **zero**; every average and percentage is **null**. That is not
an inconsistency, it is the rule this codebase already applies twice:

    completed_sessions   0      "zero is a real answer"
    attendance_rate      null   "zero percent says never shows up"

A count over no rows *is* nought. A ratio over no rows is unknown, and rendering
a brand-new mentor as nought out of five would be a lie the card cannot take
back.

THE PERCENTAGE IS THE API'S, NOT THE CLIENT'S
=============================================
Both the average and the percentage are published, derived here, and pinned to
each other by a test. Publishing only the average would put the mapping in every
client that renders it — the second copy of one rule that non-negotiable #8
calls a defect — and publishing only the percentage would lose the ordinal a
future display might want.

**Rounded in SQL, never at the boundary.** `attendance_rate` records why:
`round()` returns numeric, so a Python-side `int()` refuses the value that
arrives. It matters twice here, because PostgreSQL rounds halves *away from
zero* and Python rounds them *to even* — `round(2.5)` is 3 in one and 2 in the
other. One rounding, in one place, or the two disagree on exactly the values a
three-point scale produces most often.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import Integer, Numeric, Select, and_, case, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import SessionRole
from app.domain.mentor_stats import Window
from app.domain.reviews import (
    MENTOR_RATINGS,
    ORDINAL_SCALE,
    OVERALL_STANDS_ALONE_FROM,
    RECOMMEND_SCALE,
    WOULD_RECOMMEND_FROM,
)
from app.infra.db.models.reviews import Review
from app.infra.db.predicates import during
from app.infra.db.review_topics import offering_counts

__all__ = [
    "card_summary",
    "mentor_review_stats",
    "profile_summary",
    "published",
    "review_value",
    "window_summary",
    "words_between",
]

#: The top of each scale, which is what a percentage divides by. Register
#: question 2, answered from the display: `97% Recommended` over three reviews
#: can only come from `mean / max` — three people cannot produce 97% as a
#: promoter fraction, and a normalised `(v-1)/(max-1)` would render 96%.
_ORDINAL_MAX = ORDINAL_SCALE[1]
_RECOMMEND_MAX = RECOMMEND_SCALE[1]


def published(mentor: Any) -> Any:
    """The reviews that count towards a mentor's public figures.

    **Character for character the predicate of `ix_reviews_mentor_valuable`**,
    which is partial on `deleted_at IS NULL AND reviewed_for_role = 'mentor'`. If
    the two drift the index silently stops applying and nothing fails — the
    query still answers, just by reading the table.

    `reviewed_for_role` is not redundant with `reviewed_for`. That column names a
    *user*, and a user is a mentor to one person and a mentee to another; the day
    a mentor reviews a mentee, an aggregate filtering on the id alone starts
    counting the wrong rows.

    **Withdrawn reviews are excluded here and counted everywhere else.** A review
    taken down by moderation must not move an average — but it still happened,
    so it still holds its session's slot and still suppresses the interval.
    """
    return and_(
        Review.reviewed_for == mentor,
        Review.reviewed_for_role == SessionRole.MENTOR,
        Review.deleted_at.is_(None),
    )


def _average(column: Any) -> Any:
    """A mean to two places, or ``NULL`` over no rows.

    Two places rather than one because the percentage is derived from this
    number: a display rounding would make the pair fail its own drift test on
    values a three-point scale reaches routinely.
    """
    return cast(func.round(cast(func.avg(column), Numeric), 2), Numeric(5, 2))


def _percent(column: Any, high: int) -> Any:
    """A whole-number percentage of the scale's top, or ``NULL`` over no rows.

    **The arithmetic is `numeric`, and a float anywhere in it is the bug this
    function shipped with.** A Python `100.0` binds as `float8`; `float8 *
    numeric` resolves to `float8`; and `round(float8)` is `rint()`, which rounds
    ties **half to even** — the exact opposite of the half-away-from-zero rule
    this module's docstring states and `test_the_percentage_is_the_average_scaled`
    asserts.

    It is reachable on ordinary data, not a corner: eight reviews averaging
    `1.875` give `62.5`, which the float path published as `62` while the pin
    computed `63`. The pin passed only because its fixture never landed on a tie.

    `NULL` propagates through `avg()` on its own, so no `CASE` produces it — an
    average over nothing is already unknown, and scaling it keeps it unknown.
    """
    return cast(func.round(cast(func.avg(column), Numeric) * 100 / high), Integer)


def _in_ten(condition: Any) -> Any:
    """How many in ten of the rows meet `condition`, whole, or ``NULL`` over none.

    A **share of rows**, where `_percent` is a mean of a scale — "9 in 10 would
    recommend" counts people, and an average score of 9 does not say that. The
    arithmetic is `numeric` for the reason `_percent` gives, so a tie rounds half
    away from zero like every other figure here; `NULLIF` makes no rows `NULL`
    rather than a division by zero.
    """
    met = cast(func.count().filter(condition), Numeric)
    return cast(func.round(met * 10 / func.nullif(func.count(), 0)), Integer)


def review_value() -> Any:
    """One review's session value: its `overall_rating`, or its
    `valuable_rating` when it was written before the stars existed.

    **The one statement of it** — the `X/5` beside a review on every list, and
    the per-review term of a mentor's blended average below, so the badge and
    the figure it adds up to cannot disagree.
    """
    return func.coalesce(Review.overall_rating, Review.valuable_rating)


def words_between(bounds: tuple[int, int]) -> Any:
    """The public words are this long, padding not counted: what makes a review
    quotable. Each place that quotes has its own bounds."""
    return func.char_length(func.btrim(Review.public_review)).between(*bounds)


def _session_value() -> Any:
    """A mentor's session value, over the rows `published()` selects.

    From `OVERALL_STANDS_ALONE_FROM` published overall ratings on, the mean of
    those alone; below it, the mean of `review_value()` over every review, each
    counted once. `count(column)` skips nulls, so it counts overall ratings and
    nothing else. `NULL` over no rows, as every average here is.
    """
    return case(
        (
            func.count(Review.overall_rating) >= OVERALL_STANDS_ALONE_FROM,
            _average(Review.overall_rating),
        ),
        else_=_average(review_value()),
    )


def card_summary(mentor: Any) -> tuple[Select[Any], Select[Any]]:
    """The two figures a discovery card shows: how many, and how valuable.

    **Two scalar subqueries rather than a lateral, and the plan position is why.**
    A lateral joins in the `FROM`, so it is evaluated for every row that passes
    the `WHERE` — before the sort. `_card()` feeds the *search* path too, whose
    `ORDER BY ts_rank_cd` has to materialise every match before taking the top
    N, so a broad `?q=` would run the aggregate once per matching mentor rather
    than once per card. `_document()` records the shape that avoids it: the
    completed-session count "runs *after* the page limit, `loops=21` in the
    plan". These follow it.

    The extra scan per row is the price: two index-only probes per card instead
    of one. Twenty-one rows pay it; a thousand matches do not.

    **Deliberately narrower than the profile's, and the index is why.**
    `ix_reviews_mentor_valuable` covers `(reviewed_for, valuable_rating,
    overall_rating)` under
    the same partial predicate `published()` states, so these two are answered by
    an index-only scan — measured at zero heap fetches over 36,000 reviews.
    Adding the four ordinals or the recommend score here would put columns the
    index does not carry into a query that runs **once per card**, turning twenty
    index-only scans into twenty heap scans on the page a mentee lands on.

    That is a different question from the profile's, not a smaller copy of it.
    What the two share is `published()` and the rounding helpers, which is where
    the rules actually live.
    """
    return (
        select(func.count()).select_from(Review).where(published(mentor)).correlate_except(Review),
        select(_session_value())
        .select_from(Review)
        .where(published(mentor))
        .correlate_except(Review),
    )


def window_summary(mentor: Any, window: Window) -> tuple[Any, Any]:
    """How many published reviews were written in ``window``, and their mean
    `review_value()`, as two scalar subqueries (decision 246).

    **One formula in every window, unlike the profile's.** `_session_value()`
    switches from the blended mean to overall ratings alone once
    `OVERALL_STANDS_ALONE_FROM` of them exist, which is right for an all-time
    figure and wrong for a trend: a quiet window and a busy one would be
    averaged by different rules. This is always the mean of each review's own
    value, the `X/5` its badge shows, so two windows differ only in which
    reviews they hold. Placed by when the review was written; a migrated
    review with no session still has that time.
    """
    rows = and_(published(mentor), during(Review.created_at, window))
    return (
        select(func.count()).select_from(Review).where(rows).scalar_subquery(),
        select(_average(review_value())).select_from(Review).where(rows).scalar_subquery(),
    )


def profile_summary(mentor: Any) -> Select[Any]:
    """Every public figure about one mentor's reviews, in one pass.

    Six aggregates over the same rows, which is why this is a lateral rather than
    six correlated scalar subqueries: those would scan the same rows six times.
    `top_qualification()` is the precedent — a lateral when several columns come
    from one set, a scalar subquery when it is one value.

    Read once per profile, so the heap fetches the four ordinals and the
    recommend score require are paid on a page that renders one mentor.
    """
    columns: list[Any] = [
        func.count().label("review_count"),
        _session_value().label("session_value"),
        _percent(Review.nps_recommend_score, _RECOMMEND_MAX).label("recommended_percent"),
        _in_ten(Review.nps_recommend_score >= WOULD_RECOMMEND_FROM).label("would_recommend_in_10"),
    ]
    for rating in MENTOR_RATINGS:
        column = getattr(Review, rating)
        columns.append(_average(column).label(f"{rating}_average"))
        columns.append(_percent(column, _ORDINAL_MAX).label(f"{rating}_percent"))

    return select(*columns).select_from(Review).where(published(mentor))


async def mentor_review_stats(session: AsyncSession, mentor: UUID) -> dict[str, Any]:
    """The profile's block, resolved.

    Aggregates over no rows still produce a row, so a mentor nobody has reviewed
    comes back as a count of zero and nulls rather than as `None` — which is why
    this returns a dict and the caller needs no fallback.

    `review_topics` is the same `published()` rows counted per service offering
    (decision 283), a second statement because it is one row per offering.
    """
    row = (await session.execute(profile_summary(mentor))).mappings().one()
    topics = await session.execute(offering_counts(published(mentor)))
    return dict(row) | {"review_topics": [dict(topic) for topic in topics.mappings()]}
