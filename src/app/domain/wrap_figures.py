"""A mentor's year-end wrap figures, worked out from their held sessions
(decision 379, PRD 32 "Metric definitions").

**Nothing here decides which sessions count.** The rows come from
`infra.db.wrap_figures`, which reads them with the app's own `held()` and
`counted_minutes()`; this module only adds them up, in the mentor's own time
zone for months and weekdays. A tie takes the earlier month, or the earlier day
of the week. Percentages are whole numbers 0-100, rounded half up, except the
share, which has one decimal.

The minutes quiz, its comparison and the goals' starting values are the
founder's rules of 10 Dec, so a PM who leaves them out of the content file
still gets a sensible letter.
"""

from __future__ import annotations

import datetime as dt
import math
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from uuid import UUID
from zoneinfo import ZoneInfo

from app.domain.analytics import rate, rounded, whole

__all__ = [
    "AllTime",
    "Comparison",
    "GoalLimits",
    "GoalValues",
    "Held",
    "LetterFigures",
    "MinutesQuiz",
    "Rating",
    "Tally",
    "TopicShare",
    "comparison",
    "goal_starts",
    "letter_figures",
    "minutes_quiz",
    "months_between",
    "pct",
    "rating",
    "share_pct",
    "tally",
    "top_pct",
    "topic_shares",
]

#: The share scene shows only at this share of all mentoring minutes, or more.
SHARE_FLOOR_PCT = 5
#: "Top n%" shows only inside this.
TOP_CEILING_PCT = 10
#: The topics scene shows at most this many.
TOPICS_SHOWN = 5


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

    @property
    def active_months(self) -> int:
        return sum(1 for n in self.months if n)

    @property
    def busiest_month(self) -> int:
        """1-12; the earlier month on a tie."""
        return self.months.index(max(self.months)) + 1

    @property
    def favourite_day(self) -> int:
        """ISO weekday 1-7; the earlier day on a tie."""
        return self.weekdays.index(max(self.weekdays)) + 1

    @property
    def favourite_day_pct(self) -> int:
        return pct(max(self.weekdays), self.sessions)


def tally(rows: Iterable[Held], zone: ZoneInfo) -> Tally:
    """Every count the letter needs from the mentor's held sessions."""
    rows = list(rows)
    months, weekdays = [0] * 12, [0] * 7
    per_mentee: Counter[UUID] = Counter()
    topics: Counter[str] = Counter()
    with_topic = 0
    for row in rows:
        local = row.starts_at.astimezone(zone)
        months[local.month - 1] += 1
        weekdays[local.isoweekday() - 1] += 1
        per_mentee[row.mentee_id] += 1
        if row.topics:
            with_topic += 1
            topics.update(set(row.topics))
    return Tally(
        sessions=len(rows),
        minutes=sum(row.minutes for row in rows),
        mentees=len(per_mentee),
        returning=sum(1 for n in per_mentee.values() if n >= 2),
        months=months,
        weekdays=weekdays,
        topic_counts=dict(topics),
        with_topic=with_topic,
    )


@dataclass(frozen=True, slots=True)
class TopicShare:
    slug: str
    display_name: str
    pct: int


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


def top_pct(mentor: UUID, minutes: Mapping[UUID, int]) -> int | None:
    """The mentor's rank by minutes among ``minutes``' mentors as a top
    percent, rounded up; ``None`` outside `TOP_CEILING_PCT`. Mentors on equal
    minutes share the better rank."""
    if mentor not in minutes:
        return None
    rank = 1 + sum(1 for other in minutes.values() if other > minutes[mentor])
    top = math.ceil(rank * 100 / len(minutes))
    return top if top <= TOP_CEILING_PCT else None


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


#: The comparison's units: a 90-minute university lecture from 1,000 minutes,
#: a 45-minute class period under it. The PM writes their words.
LECTURE_FROM_MINUTES = 1000
LECTURE_MINUTES = 90
CLASS_PERIOD_MINUTES = 45


@dataclass(frozen=True, slots=True)
class Comparison:
    unit_minutes: int
    count: int


def comparison(minutes: int, unit: int | None = None) -> Comparison:
    """How many ``unit``-minute blocks the minutes make; the founder's unit by
    minutes when the PM names none."""
    if unit is None:
        unit = LECTURE_MINUTES if minutes >= LECTURE_FROM_MINUTES else CLASS_PERIOD_MINUTES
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


@dataclass(frozen=True, slots=True)
class Rating:
    """The mean of the window's published reviews, out of 5, one decimal."""

    value: float
    count: int


def rating(count: int, mean: Decimal | float | None) -> Rating | None:
    """``None`` with no review, which drops the rating scene."""
    if not count or mean is None:
        return None
    value = rounded(mean)
    return None if value is None else Rating(value=value, count=count)


@dataclass(frozen=True, slots=True)
class AllTime:
    """The member-since counters: no window."""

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
    top_pct: int | None
    topics: list[TopicShare]
    rating: Rating | None


def letter_figures(
    counts: Tally,
    *,
    all_time: AllTime,
    share: float | None,
    top: int | None,
    topics: list[TopicShare],
    reviews: Rating | None,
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
        top_pct=top,
        topics=topics,
        rating=reviews,
    )
