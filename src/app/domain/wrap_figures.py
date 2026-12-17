"""A mentor's year-end wrap figures, worked out from their held sessions
(decision 379, PRD 32 "Metric definitions").

**Nothing here decides which sessions count.** The rows come from
`infra.db.wrap_figures`, which reads them with the app's own `held()` and
`counted_minutes()`; this module only adds them up, in the mentor's own time
zone for months and weekdays. A tie takes the earlier month; the favourite
day's tie takes the day of the latest tied session. Percentages are whole
numbers 0-100, rounded half up, except the share, which has one decimal.

The minutes quiz, its comparison and the goals' starting values are the
founder's rules of 10 Dec, so a PM who leaves them out of the content file
still gets a sensible letter.
"""

from __future__ import annotations

import calendar
import datetime as dt
import math
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from uuid import UUID
from zoneinfo import ZoneInfo

from app.domain.analytics import rate, rounded, whole
from app.domain.wrap_topics import CANONICAL_TOPICS, CanonicalTopic, canonical_of, families_of

__all__ = [
    "MIN_REVIEW_WORDS",
    "AllTime",
    "Comparison",
    "GoalLimits",
    "GoalValues",
    "Held",
    "LetterFigures",
    "MinutesQuiz",
    "Rating",
    "Tally",
    "TopTopic",
    "TopicShare",
    "WrittenReview",
    "canonical_bookings",
    "canonical_shares",
    "clear_favourite_day",
    "comparison",
    "goal_starts",
    "letter_figures",
    "minutes_quiz",
    "months_between",
    "pct",
    "ranked_topics",
    "rating",
    "share_pct",
    "shown_reviews",
    "tally",
    "top_days",
    "top_topic",
    "topic_shares",
    "weekday_name",
    "with_picks",
    "worth_showing",
]

#: The share scene shows only at this share of all mentoring minutes, or more.
SHARE_FLOOR_PCT = 5
#: The topics scene shows at most this many.
TOPICS_SHOWN = 5


def top_days(weekdays: Sequence[int]) -> frozenset[int]:
    """The ISO weekdays tied for the most sessions; none in a year without
    one. Every mentor with a session has a day (owner, 17 Dec: no minimum)."""
    if not any(weekdays):
        return frozenset()
    most = max(weekdays)
    return frozenset(day for day, n in enumerate(weekdays, start=1) if n == most)


def weekday_name(day: int) -> str:
    """ISO weekday ``day`` (1 Monday) as its English name."""
    return calendar.day_name[day - 1]


def clear_favourite_day(weekdays: Sequence[int]) -> bool:
    """The week has one favourite day worth naming (`top_days` holds one)."""
    return len(top_days(weekdays)) == 1


def pct(part: int, total: int) -> int:
    """``part`` as a whole percent of ``total``, rounded half up; 0 of none."""
    return whole(Decimal(part) * 100 / total) if total else 0


@dataclass(frozen=True, slots=True)
class Held:
    """One session the mentor held in the window, as `infra` read it."""

    mentee_id: UUID
    starts_at: dt.datetime
    minutes: int
    #: The service offerings it was about (slugs); empty when none is known.
    topics: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Tally:
    #: Completed sessions only (owner, 15 Dec): every count here is over them.
    sessions: int
    minutes: int
    mentees: int
    #: Mentees with two or more of these sessions with this mentor.
    returning: int
    #: Sessions per calendar month, January first, in the mentor's time zone.
    months: list[int]
    #: Sessions per ISO weekday, Monday first, in the mentor's time zone.
    weekdays: list[int]
    #: Sessions per offering slug, over the sessions that have one.
    topic_counts: Mapping[str, int] = field(default_factory=dict)
    #: How many sessions had any topic: what topic shares divide by.
    with_topic: int = 0
    #: Sessions per canonical topic (`wrap_topics`); a session counts once
    #: towards each canonical topic it covers.
    canonical_counts: Mapping[str, int] = field(default_factory=dict)
    #: Sessions per topic family, likewise.
    family_counts: Mapping[str, int] = field(default_factory=dict)
    #: How many sessions had a canonical topic.
    with_canonical: int = 0
    #: Each session's date in the mentor's time zone, the earliest first.
    session_days: tuple[dt.date, ...] = ()
    #: The families of the most recent completed session with a family.
    latest_families: frozenset[str] = frozenset()
    #: Each canonical topic's most recent session date: `top_topic`'s last tie-break.
    last_canonical: Mapping[str, dt.date] = field(default_factory=dict)

    @property
    def active_months(self) -> int:
        return sum(1 for n in self.months if n)

    @property
    def busiest_month(self) -> int:
        """1-12; the earlier month on a tie."""
        return self.months.index(max(self.months)) + 1

    @property
    def favourite_day(self) -> int:
        """ISO weekday 1-7 with the most sessions. On a tie, the tied day of
        the most recent session (the designer's rule, so the day page and its
        stamp agree); the earlier day when no session says."""
        most = max(self.weekdays)
        tied = {day for day, n in enumerate(self.weekdays, start=1) if n == most}
        for day in reversed(self.session_days):
            if day.isoweekday() in tied:
                return day.isoweekday()
        return min(tied)

    @property
    def favourite_day_pct(self) -> int:
        return pct(max(self.weekdays), self.sessions)


def tally(rows: Iterable[Held], zone: ZoneInfo) -> Tally:
    """Every count the letter needs from the mentor's held sessions."""
    rows = sorted(rows, key=lambda row: row.starts_at)
    months, weekdays = [0] * 12, [0] * 7
    per_mentee: Counter[UUID] = Counter()
    topics: Counter[str] = Counter()
    canonical: Counter[str] = Counter()
    families: Counter[str] = Counter()
    latest: frozenset[str] = frozenset()
    last: dict[str, dt.date] = {}
    with_topic = with_canonical = 0
    for row in rows:
        local = row.starts_at.astimezone(zone)
        months[local.month - 1] += 1
        weekdays[local.isoweekday() - 1] += 1
        per_mentee[row.mentee_id] += 1
        if row.topics:
            with_topic += 1
            topics.update(set(row.topics))
        mine = canonical_of(row.topics)
        if mine:
            with_canonical += 1
            canonical.update(mine)
            last.update(dict.fromkeys(mine, local.date()))
            latest = families_of(row.topics)
            families.update(latest)
    return Tally(
        sessions=len(rows),
        minutes=sum(row.minutes for row in rows),
        mentees=len(per_mentee),
        returning=sum(1 for n in per_mentee.values() if n >= 2),
        months=months,
        weekdays=weekdays,
        topic_counts=dict(topics),
        with_topic=with_topic,
        canonical_counts=dict(canonical),
        family_counts=dict(families),
        with_canonical=with_canonical,
        session_days=tuple(row.starts_at.astimezone(zone).date() for row in rows),
        latest_families=latest,
        last_canonical=last,
    )


@dataclass(frozen=True, slots=True)
class TopTopic:
    """The canonical topic with the most sessions, and how many."""

    key: str
    display_name: str
    sessions: int


def canonical_bookings(bookings: Iterable[Sequence[str]]) -> dict[str, int]:
    """Bookings per canonical topic, each booking's topics (offering slugs)
    given; a booking counts once towards each canonical topic it covers."""
    counts: Counter[str] = Counter()
    for topics in bookings:
        counts.update(canonical_of(topics))
    return dict(counts)


def ranked_topics(counts: Tally, booked: Mapping[str, int] | None = None) -> list[CanonicalTopic]:
    """The mentor's canonical topics, the most completed sessions first; a tie
    goes to the more bookings of any outcome (``booked``, `canonical_bookings`),
    then the more recent session (owner, 15 Dec). The one order behind both
    `top_topic` and `canonical_shares`, so the topics page's first is the top."""
    booked = booked or {}
    mine = [t for t in CANONICAL_TOPICS if counts.canonical_counts.get(t.key, 0)]
    return sorted(
        mine,
        key=lambda t: (
            counts.canonical_counts[t.key],
            booked.get(t.key, 0),
            counts.last_canonical.get(t.key, dt.date.min),
        ),
        reverse=True,
    )


def top_topic(counts: Tally, booked: Mapping[str, int] | None = None) -> TopTopic | None:
    """The first of `ranked_topics`; ``None`` with no canonical topic."""
    ranked = ranked_topics(counts, booked)
    if not ranked:
        return None
    best = ranked[0]
    return TopTopic(best.key, best.display_name, counts.canonical_counts[best.key])


@dataclass(frozen=True, slots=True)
class TopicShare:
    #: An offering slug (`topic_shares`) or a canonical topic key (`canonical_shares`).
    slug: str
    display_name: str
    pct: int


def canonical_shares(
    counts: Tally, booked: Mapping[str, int] | None = None, *, limit: int = TOPICS_SHOWN
) -> list[TopicShare]:
    """The letter's topics: canonical topics in `ranked_topics` order, each as
    a share of the sessions with a canonical topic (frontend, 15 Dec: the
    page's first must be `top_topic`)."""
    return [
        TopicShare(
            t.key, t.display_name, pct(counts.canonical_counts[t.key], counts.with_canonical)
        )
        for t in ranked_topics(counts, booked)[:limit]
    ]


def topic_shares(
    counts: Tally,
    names: Mapping[str, str],
    order: Sequence[str],
    *,
    limit: int = TOPICS_SHOWN,
) -> list[TopicShare]:
    """The top ``limit`` topics by share of the sessions that have one; a
    tie follows the platform's order of offerings. A session whose type
    covers two offerings counts towards both, as the admin analytics' topics do, so the
    shares can add up to more than 100."""
    rank = {slug: i for i, slug in enumerate(order)}
    ranked = sorted(
        (slug for slug in counts.topic_counts if slug in names),
        key=lambda slug: (-counts.topic_counts[slug], rank.get(slug, len(rank)), slug),
    )
    return [
        TopicShare(slug, names[slug], pct(counts.topic_counts[slug], counts.with_topic))
        for slug in ranked[:limit]
    ]


def share_pct(mine: int, everyone: int) -> float | None:
    """The mentor's minutes as a share of every letter mentor's, one decimal;
    ``None`` under `SHARE_FLOOR_PCT`, which drops the scene."""
    if not everyone:
        return None
    share = rate(mine, everyone)
    return share if share is not None and share >= SHARE_FLOOR_PCT else None


@dataclass(frozen=True, slots=True)
class MinutesQuiz:
    min: int
    max: int
    step: int
    start: int
    tolerance: int


def minutes_quiz(real: int) -> MinutesQuiz:
    """The slider: max is 1.5 times the real minutes, rounded up to the next
    50 under 1,000 and the next 100 from there; it starts at half the max on a
    step; steps are 10 up to a max of 1,000, then 50; "almost exactly right"
    is within 10% of the real number, and never under 10."""
    raw = Decimal(real) * 3 / 2
    unit = 50 if raw < 1000 else 100
    top = max(unit, math.ceil(raw / unit) * unit)
    step = 10 if top <= 1000 else 50
    start = whole(Decimal(top) / 2 / step) * step
    return MinutesQuiz(
        min=0, max=top, step=step, start=start, tolerance=max(10, whole(Decimal(real) / 10))
    )


#: The comparison's units, by tier (owner, 15 Dec: each tier's design): a
#: 90-minute university lecture for an active mentor, a 50-minute class
#: period for a light one. The PM writes their words.
LECTURE_MINUTES = 90
CLASS_PERIOD_MINUTES = 50


@dataclass(frozen=True, slots=True)
class Comparison:
    unit_minutes: int
    count: int


def comparison(minutes: int, *, active: bool, unit: int | None = None) -> Comparison:
    """How many ``unit``-minute blocks the minutes make, rounded half up; the
    tier's unit when the PM names none (``active``: the active tier)."""
    if unit is None:
        unit = LECTURE_MINUTES if active else CLASS_PERIOD_MINUTES
    return Comparison(unit_minutes=unit, count=whole(Decimal(minutes) / unit))


@dataclass(frozen=True, slots=True)
class GoalValues:
    mentees: int
    hours: int
    sessions: int


@dataclass(frozen=True, slots=True)
class GoalLimits:
    """Each goal's ``(low, high)``, both included."""

    mentees: tuple[int, int]
    hours: tuple[int, int]
    sessions: tuple[int, int]


#: What a mentor may set for next year (PRD 32).
GOAL_LIMITS = GoalLimits(mentees=(1, 200), hours=(5, 500), sessions=(1, 300))
#: How far each stepper moves.
GOAL_STEPS = GoalValues(mentees=1, hours=5, sessions=1)
#: Next year's suggested lift over this one.
GOAL_LIFT = Decimal("1.2")


def _clamped(value: Decimal, limits: tuple[int, int]) -> int:
    low, high = limits
    return min(high, max(low, math.ceil(value)))


def goal_starts(*, mentees: int, minutes: int, sessions: int) -> GoalValues:
    """Where the 2027 steppers start: this year's figure plus 20%, rounded up,
    inside the limits."""
    return GoalValues(
        mentees=_clamped(Decimal(mentees) * GOAL_LIFT, GOAL_LIMITS.mentees),
        hours=_clamped(Decimal(minutes) / 60 * GOAL_LIFT, GOAL_LIMITS.hours),
        sessions=_clamped(Decimal(sessions) * GOAL_LIFT, GOAL_LIMITS.sessions),
    )


def months_between(since: dt.datetime, until: dt.datetime) -> int:
    """Whole calendar months from ``since`` to ``until``: 13 Sep to 12 Dec is
    two, to 13 Dec three."""
    months = (until.year - since.year) * 12 + until.month - since.month
    return max(0, months - (1 if until.day < since.day else 0))


#: The top of the review scale.
TOP_RATING = 5


@dataclass(frozen=True, slots=True)
class Rating:
    """The mean of the window's published reviews, out of 5, one decimal."""

    value: float
    count: int
    #: Every review gave the top value: the unrounded mean is exactly 5, which
    #: a 4.95 that `value` shows as 5.0 is not.
    all_top: bool = False


def rating(count: int, mean: Decimal | float | None) -> Rating | None:
    """``None`` with no review, which drops the rating scene."""
    if not count or mean is None:
        return None
    value = rounded(mean)
    if value is None:
        return None
    return Rating(value=value, count=count, all_top=Decimal(str(mean)) == TOP_RATING)


@dataclass(frozen=True, slots=True)
class WrittenReview:
    """A published review with words, as the reviews scene shows it, with
    its reviewer's first name and nothing more of who wrote it."""

    #: The review's id, as `content.quotes` name reviews.
    id: str
    text: str
    #: Its session value out of 5 (`review_value()`); ``None`` without one.
    stars: float | None
    #: When it was written, in the mentor's time zone.
    written_on: dt.date
    #: The reviewer's first name; ``None`` once they left or have none.
    mentee_first_name: str | None
    #: Its "would you recommend" answer, 1-10 (frontend, 15 Dec: the card's
    #: "Recommends 10/10"); ``None`` where no answer is known.
    recommend_score: int | None = None


#: The reviews scene shows at most this many.
REVIEWS_SHOWN = 4
#: A review shorter than this many words ("Everything") is not shown unless
#: the team picks it (owner, 13 Dec: content-worthy reviews only).
MIN_REVIEW_WORDS = 6


def worth_showing(review: WrittenReview) -> bool:
    """Whether a review says enough to show without the team picking it."""
    return len(review.text.split()) >= MIN_REVIEW_WORDS


def shown_reviews(
    written: Sequence[WrittenReview], picked: Sequence[str] = ()
) -> list[WrittenReview]:
    """The reviews a letter shows: the team's picks (`quote_review_ids`) in
    their order, else the newest that are `worth_showing`; at most
    `REVIEWS_SHOWN` either way. A pick not among ``written`` is skipped here
    and refused at load (`wrap_content.fill_problem`)."""
    by_id = {review.id: review for review in written}
    chosen = [by_id[review] for review in picked if review in by_id]
    if chosen:
        return chosen[:REVIEWS_SHOWN]
    return [review for review in written if worth_showing(review)][:REVIEWS_SHOWN]


@dataclass(frozen=True, slots=True)
class AllTime:
    """The member-since counters: no window."""

    #: Whole months since the mentor began mentoring (`MentorWrap.member_since`).
    months: int
    mentees: int
    sessions: int


@dataclass(frozen=True, slots=True)
class LetterFigures:
    """Every number one mentor's letter shows (contract `WireWrapFigures`)."""

    sessions: int
    minutes: int
    mentees: int
    returning: int
    all_time: AllTime
    months: list[int]
    active_months: int
    busiest_month: int
    favourite_day: int
    favourite_day_pct: int
    weekdays: list[int]
    share_pct: float | None
    topics: list[TopicShare]
    rating: Rating | None
    #: The mentor's first session ever (completed, or attended with the mentee
    #: missing), in their time zone.
    first_session_date: dt.date | None = None
    #: Each held session's date this year, in their time zone, the earliest first.
    session_dates: list[dt.date] = field(default_factory=list)
    top_topic: TopTopic | None = None
    #: The reviews the letter shows (`shown_reviews`); the team's picks
    #: replace them through `with_picks`.
    reviews: list[WrittenReview] = field(default_factory=list)
    #: Every written review before the window ends, the newest first: what
    #: `reviews` is chosen from. Not served.
    written: list[WrittenReview] = field(default_factory=list)


def letter_figures(
    counts: Tally,
    *,
    all_time: AllTime,
    share: float | None,
    reviews: Rating | None,
    first_session_date: dt.date | None = None,
    written: Sequence[WrittenReview] = (),
    booked: Mapping[str, int] | None = None,
) -> LetterFigures:
    return LetterFigures(
        sessions=counts.sessions,
        minutes=counts.minutes,
        mentees=counts.mentees,
        returning=counts.returning,
        all_time=all_time,
        months=counts.months,
        active_months=counts.active_months,
        busiest_month=counts.busiest_month,
        favourite_day=counts.favourite_day,
        favourite_day_pct=counts.favourite_day_pct,
        weekdays=counts.weekdays,
        share_pct=share,
        topics=canonical_shares(counts, booked),
        rating=reviews,
        first_session_date=first_session_date,
        session_dates=list(counts.session_days),
        top_topic=top_topic(counts, booked),
        reviews=shown_reviews(written),
        written=list(written),
    )


def with_picks(figures: LetterFigures, picked: Sequence[str]) -> LetterFigures:
    """``figures`` with the reviews the team picked, when it picked any."""
    return replace(figures, reviews=shown_reviews(figures.written, picked))
