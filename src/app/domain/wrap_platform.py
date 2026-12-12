"""The Platform wrap's figures, added up from every letter mentor's sessions
(decision 379, PRD 32 "Platform figures").

**Nothing here decides which sessions count.** The rows are the letters' own:
`infra.db.wrap_figures` reads every letter mentor's held sessions, and this
module adds them up, so a mentor's letter and the platform's year cannot
disagree. Months and weekdays are counted in each session's mentor's time
zone, as that mentor's letter counts them. Mentees are distinct across the
platform; pairs are distinct mentor-mentee pairs, which is each mentor's own
mentee count summed. Topic shares are over sessions with a topic. Booked and
its share of all time are requests (`YearCount`), read by the infra layer.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID
from zoneinfo import ZoneInfo

from app.domain.analytics import whole
from app.domain.wrap_figures import Held, Rating, Tally, TopicShare, pct, tally, topic_shares

__all__ = [
    "DESTINATIONS_SHOWN",
    "ORIGINS_SHOWN",
    "PLATFORM_TOPICS_SHOWN",
    "CountryCount",
    "PlatformFigures",
    "PlatformTally",
    "YearCount",
    "average_minutes",
    "platform_figures",
    "platform_tally",
]


#: How many of each list the Platform wrap shows, most first (frontend, 11 Dec).
PLATFORM_TOPICS_SHOWN = 6
ORIGINS_SHOWN = 7
DESTINATIONS_SHOWN = 5


@dataclass(frozen=True, slots=True)
class PlatformTally:
    """Every letter mentor's sessions added up."""

    counts: Tally
    mentors: int
    pairs: int


def platform_tally(per_mentor: Iterable[tuple[Sequence[Held], ZoneInfo]]) -> PlatformTally:
    """``per_mentor``: each letter mentor's held sessions and their time zone."""
    months, weekdays = [0] * 12, [0] * 7
    per_mentee: Counter[UUID] = Counter()
    topics: Counter[str] = Counter()
    sessions = minutes = with_topic = pairs = mentors = 0
    for rows, zone in per_mentor:
        mine = tally(rows, zone)
        mentors += 1
        pairs += mine.mentees
        sessions += mine.sessions
        minutes += mine.minutes
        with_topic += mine.with_topic
        topics.update(mine.topic_counts)
        months = [a + b for a, b in zip(months, mine.months, strict=True)]
        weekdays = [a + b for a, b in zip(weekdays, mine.weekdays, strict=True)]
        per_mentee.update(row.mentee_id for row in rows)
    counts = Tally(
        sessions=sessions,
        minutes=minutes,
        mentees=len(per_mentee),
        returning=sum(1 for n in per_mentee.values() if n >= 2),
        months=months,
        weekdays=weekdays,
        topic_counts=dict(topics),
        with_topic=with_topic,
    )
    return PlatformTally(counts=counts, mentors=mentors, pairs=pairs)


def average_minutes(minutes: int, sessions: int) -> int:
    """The average session's whole minutes, rounded half up; 0 with none."""
    return whole(Decimal(minutes) / sessions) if sessions else 0


@dataclass(frozen=True, slots=True)
class YearCount:
    """One calendar year's held sessions and requests, for the year grid."""

    year: int
    sessions: int
    sessions_booked: int


@dataclass(frozen=True, slots=True)
class CountryCount:
    code: str
    name: str
    mentees: int


@dataclass(frozen=True, slots=True)
class PlatformFigures:
    """Every number the Platform wrap shows."""

    mentees: int
    mentors: int
    pairs: int
    minutes: int
    #: Held: `held()` sessions of letter mentors, as the letters count them.
    sessions: int
    #: Requests made in the window (`analytics_sessions.requests`).
    sessions_booked: int
    avg_session_minutes: int
    #: ``sessions_booked`` over every request ever made, so both move together
    #: if the definition of booked changes (frontend, 11 Dec).
    share_of_all_time_pct: int
    booked_by_year: list[YearCount]
    months: list[int]
    weekdays: list[int]
    busiest_month: int | None
    favourite_day: int | None
    favourite_day_pct: int
    topics: list[TopicShare]
    origins: list[CountryCount]
    destinations: list[CountryCount]
    rating: Rating | None


def platform_figures(
    counted: PlatformTally,
    *,
    sessions_booked: int,
    by_year: list[YearCount],
    names: Mapping[str, str],
    order: Sequence[str],
    origins: list[CountryCount],
    destinations: list[CountryCount],
    reviews: Rating | None,
) -> PlatformFigures:
    counts = counted.counts
    held = counts.sessions > 0
    return PlatformFigures(
        mentees=counts.mentees,
        mentors=counted.mentors,
        pairs=counted.pairs,
        minutes=counts.minutes,
        sessions=counts.sessions,
        sessions_booked=sessions_booked,
        avg_session_minutes=average_minutes(counts.minutes, counts.sessions),
        share_of_all_time_pct=pct(sessions_booked, sum(y.sessions_booked for y in by_year)),
        booked_by_year=by_year,
        months=counts.months,
        weekdays=counts.weekdays,
        busiest_month=counts.busiest_month if held else None,
        favourite_day=counts.favourite_day if held else None,
        favourite_day_pct=counts.favourite_day_pct,
        topics=topic_shares(counts, names, order, limit=PLATFORM_TOPICS_SHOWN),
        origins=origins[:ORIGINS_SHOWN],
        destinations=destinations[:DESTINATIONS_SHOWN],
        rating=reviews,
    )
