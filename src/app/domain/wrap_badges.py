"""A mentor's tier, archetype, three badges and slide rules, as the server
works them out (decision 379; the designer's engineering handoff, the owner's
calls of 12 Dec: "the server computes everything", the whole year live).

**Every word here is fixed copy owned by the handoff**, so it lives once, in
this module; the PM's content file no longer carries an archetype or stamps.
Being live, an archetype or badge can change after a mentor has seen it: the
owner chose that over freezing the year.

Counts come from `wrap_figures.Tally`: completed sessions only (owner,
15 Dec), for every count and stamp here.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import Any, Literal
from uuid import UUID

from app.domain.analytics import whole
from app.domain.wrap_figures import Tally, top_days
from app.domain.wrap_topics import PATHFINDER, WORDSMITH

__all__ = [
    "ACTIVE_FROM",
    "ARCHETYPES",
    "Archetype",
    "Badge",
    "Rules",
    "Standing",
    "Travel",
    "WrapDoc",
    "activity_badge",
    "archetypes",
    "day_badge",
    "joining_badge",
    "light_archetype",
    "rules",
    "stamps",
    "standing",
    "tier",
    "travel",
    "wrap_doc",
]

Tier = Literal["active", "light"]
#: Between a period's two ends: "Aug\u2013Dec".
DASH = "\u2013"
#: A mentor with this many sessions in the year, or more, is active.
ACTIVE_FROM = 11
#: Trusted Guide ranks only mentors with this many mentees.
TRUSTED_GUIDE_MENTEES = 5
#: All-Rounder ranks only mentors with this many canonical topics of
#: `ALL_ROUNDER_SESSIONS` sessions each.
ALL_ROUNDER_TOPICS = 3
ALL_ROUNDER_SESSIONS = 2


@dataclass(frozen=True, slots=True)
class Archetype:
    key: str
    name: str
    line: str
    #: A Material Symbols name.
    icon: str


ANCHOR = Archetype(
    "anchor",
    "The Anchor",
    "The steady presence the whole community leans on. When students needed someone, "
    "you were already there.",
    "anchor",
)
TRUSTED_GUIDE = Archetype(
    "trusted_guide",
    "The Trusted Guide",
    "The mentor students come back to, because the first conversation was only the beginning.",
    "handshake",
)
STEADY_HAND = Archetype(
    "steady_hand",
    "The Steady Hand",
    "Month after month, you kept showing up. Yours is the quiet consistency students can count on.",
    "event_repeat",
)
ALL_ROUNDER = Archetype(
    "all_rounder",
    "The All-Rounder",
    "The essay, the school, the funding: whatever the question, you found a way through.",
    "hub",
)
WORDSMITH_ARCHETYPE = Archetype(
    "wordsmith",
    "The Wordsmith",
    "You help students find the right words when the words matter most.",
    "edit_note",
)
PATHFINDER_ARCHETYPE = Archetype(
    "pathfinder",
    "The Pathfinder",
    "You help students see where they could go, and how to get there.",
    "explore",
)
#: The active archetypes, in the order a tie between ranks falls.
ACTIVE_ARCHETYPES = (ANCHOR, TRUSTED_GUIDE, STEADY_HAND, ALL_ROUNDER)
ARCHETYPES = {a.key: a for a in (*ACTIVE_ARCHETYPES, WORDSMITH_ARCHETYPE, PATHFINDER_ARCHETYPE)}
_FAMILY = {WORDSMITH: WORDSMITH_ARCHETYPE, PATHFINDER: PATHFINDER_ARCHETYPE}


def tier(counts: Tally) -> Tier:
    return "active" if counts.sessions >= ACTIVE_FROM else "light"


@dataclass(frozen=True, slots=True)
class Standing:
    """What one active mentor is ranked on; ``None`` where they are not eligible.
    Larger is better on every metric."""

    anchor: tuple[int, int]
    trusted_guide: Fraction | None
    steady_hand: int
    #: The top canonical topic's share, negated, since a lower share ranks higher.
    all_rounder: Fraction | None


def standing(counts: Tally) -> Standing:
    """``counts``' four metrics. Anchor breaks a tie on sessions by mentees."""
    guide = (
        Fraction(counts.returning, counts.mentees)
        if counts.mentees >= TRUSTED_GUIDE_MENTEES
        else None
    )
    broad = sum(1 for n in counts.canonical_counts.values() if n >= ALL_ROUNDER_SESSIONS)
    rounder = (
        -Fraction(max(counts.canonical_counts.values()), counts.with_canonical)
        if broad >= ALL_ROUNDER_TOPICS
        else None
    )
    return Standing(
        anchor=(counts.sessions, counts.mentees),
        trusted_guide=guide,
        steady_hand=counts.active_months,
        all_rounder=rounder,
    )


def _ranks(values: Mapping[UUID, Any]) -> dict[UUID, int]:
    """Competition ranks (1, 2, 2, 4) of the eligible: ``None`` gets no rank."""
    scored = {m: v for m, v in values.items() if v is not None}
    return {m: 1 + sum(1 for other in scored.values() if other > v) for m, v in scored.items()}


def archetypes(standings: Mapping[UUID, Standing]) -> dict[UUID, Archetype]:
    """Every active mentor's archetype: the metric they rank best on among
    ``standings`` (every active mentor in the audience), a tie between metrics
    falling in `ACTIVE_ARCHETYPES` order."""
    ranks = [
        _ranks({m: s.anchor for m, s in standings.items()}),
        _ranks({m: s.trusted_guide for m, s in standings.items()}),
        _ranks({m: s.steady_hand for m, s in standings.items()}),
        _ranks({m: s.all_rounder for m, s in standings.items()}),
    ]
    chosen = {}
    for mentor in standings:
        _, best = min((rank[mentor], order) for order, rank in enumerate(ranks) if mentor in rank)
        chosen[mentor] = ACTIVE_ARCHETYPES[best]
    return chosen


def light_archetype(counts: Tally) -> Archetype | None:
    """The family with the most completed sessions; on a tie, the family of
    the latest such session, else Pathfinder; ``None`` with no mapped topic."""
    most = max(counts.family_counts.values(), default=0)
    if not most:
        return None
    tied = {f for f, n in counts.family_counts.items() if n == most}
    if len(tied) > 1:
        tied &= counts.latest_families
    return _FAMILY[next(iter(tied)) if len(tied) == 1 else PATHFINDER]


@dataclass(frozen=True, slots=True)
class Badge:
    key: str
    category: Literal["joining", "activity", "day"]
    name: str
    #: The label under the name: "Joined 2026", "Aug-Dec", "Tue-Thu" (an en dash).
    sub: str
    line: str
    #: A Material Symbols name.
    icon: str


def joining_badge(approved_year: int, edition_year: int) -> Badge:
    """By the year the mentor was approved, against the edition's year: the
    handoff names 2026's three, generalised so a later edition still works."""
    sub = f"Joined {approved_year}"
    if approved_year >= edition_year:
        return Badge(
            "class_of",
            "joining",
            f"Class of {edition_year}",
            sub,
            "You joined this year and made it count from the start.",
            "school",
        )
    if approved_year == edition_year - 1:
        return Badge(
            "early_believer",
            "joining",
            "Early Believer",
            sub,
            "You believed in EduFurther before most people had heard of it.",
            "rocket_launch",
        )
    return Badge(
        "founding_mentor",
        "joining",
        "Founding Mentor",
        sub,
        "You were here from the very first year, helping build EduFurther from the ground up.",
        "foundation",
    )


#: (months, badge), in calendar order; December is in the last.
_PERIODS = (
    (
        range(1, 5),
        Badge(
            "first_light",
            "activity",
            "First Light",
            f"Jan{DASH}Apr",
            "Your year started bright. You were there for students from the very first months.",
            "wb_twilight",
        ),
    ),
    (
        range(5, 8),
        Badge(
            "mid_year_mover",
            "activity",
            "Mid-Year Mover",
            f"May{DASH}Jul",
            "You hit your stride in the middle of the year, right when students needed momentum.",
            "trending_up",
        ),
    ),
    (
        range(8, 13),
        Badge(
            "momentum_maker",
            "activity",
            "Momentum Maker",
            f"Aug{DASH}Dec",
            "You saved your strongest months for last, carrying students into deadline season.",
            "bolt",
        ),
    ),
)


def activity_badge(months: list[int]) -> Badge:
    """The period with the most sessions; on a tie, the one holding the busier
    month, then the one holding the year's busiest month (`Tally.busiest_month`,
    the earlier on a tie), so the stamp never contradicts the peak the months
    chart marks (owner, 15 Dec: "stay true")."""
    peak = months.index(max(months)) + 1
    scored = [
        (sum(months[m - 1] for m in span), max(months[m - 1] for m in span), peak in span, i)
        for i, (span, _) in enumerate(_PERIODS)
    ]
    return _PERIODS[max(scored)[3]][1]


_WEEK_OPENER = Badge(
    "week_opener",
    "day",
    "Week Opener",
    "Mon",
    "You started your week by starting someone else's.",
    "start",
)
_MIDWEEK = Badge(
    "midweek_mvp",
    "day",
    "Midweek Ally",
    f"Tue{DASH}Thu",
    "Right in the middle of a busy week, you made time for someone else's future.",
    "star",
)
_FRIDAY = Badge(
    "friday_finisher",
    "day",
    "Friday Finisher",
    "Fri",
    "You closed out your week by opening doors for others.",
    "sports_score",
)
_WEEKEND = Badge(
    "weekend_hero",
    "day",
    "Weekend Hero",
    f"Sat{DASH}Sun",
    "While the world rested, you showed up.",
    "weekend",
)
#: By ISO weekday, Monday first.
_DAYS = (_WEEK_OPENER, _MIDWEEK, _MIDWEEK, _MIDWEEK, _FRIDAY, _WEEKEND, _WEEKEND)


def day_badge(weekdays: Sequence[int]) -> Badge | None:
    """The day stamp names a part of the week, not one day: it is earned when
    every day tied for the most sessions (`top_days`) earns the same stamp, so
    nine Saturdays and nine Sundays are a Weekend Hero. ``None`` when the tie
    spans two stamps or the year is too short to show a pattern."""
    earned = {_DAYS[day - 1] for day in top_days(weekdays)}
    return earned.pop() if len(earned) == 1 else None


def stamps(counts: Tally, approved_year: int, edition_year: int) -> list[Badge]:
    """Slot 1 joining, 2 activity, 3 day when the week earns one
    (`day_badge`); else only the first two."""
    badges = [joining_badge(approved_year, edition_year), activity_badge(counts.months)]
    day = day_badge(counts.weekdays)
    if day is not None:
        badges.append(day)
    return badges


@dataclass(frozen=True, slots=True)
class Travel:
    """How many trips the mentor's hours would fly. ``count`` is one-way trips
    for ``lagos_accra`` and ``lagos_london``, round trips for ``round_trip``."""

    route: Literal["lagos_accra", "lagos_london", "round_trip"]
    count: int
    #: ``count`` was rounded up: "almost".
    almost: bool


#: (fewer than these minutes, route, minutes per trip), checked in order.
_ROUTES: tuple[tuple[float, Literal["lagos_accra", "lagos_london", "round_trip"], int], ...] = (
    (3 * 60, "lagos_accra", 60),
    (20 * 60 + 1, "lagos_london", 390),
    (math.inf, "round_trip", 13 * 60),
)
#: Under this many minutes there is no trip.
TRAVEL_FROM = 120


def travel(minutes: int) -> Travel | None:
    """``None`` under two hours; otherwise the route the hours fit, the trips
    rounded half up and never fewer than one."""
    if minutes < TRAVEL_FROM:
        return None
    for below, route, per_trip in _ROUTES:
        if minutes < below:
            exact = Decimal(minutes) / per_trip
            count = max(1, whole(exact))
            return Travel(route, count, almost=count > exact)
    raise AssertionError("the last route has no ceiling")  # pragma: no cover


@dataclass(frozen=True, slots=True)
class Rules:
    """The slide rules the frontend follows (contract v2, item 8)."""

    minutes_guess: bool
    day_guess: bool
    month_view: Literal["bars", "calendar"]
    mentees_view: Literal["icons", "cards"]
    show_all_time_mentees: bool
    show_all_time_sessions: bool
    travel: Travel | None


#: The day quiz needs this many sessions, its top day this many.
DAY_GUESS_SESSIONS = 3
DAY_GUESS_TOP = 2
#: A calendar instead of bars at this many active months or fewer.
CALENDAR_AT_MOST = 4
#: Mentee cards instead of icons at this many mentees or fewer.
CARDS_AT_MOST = 6


def rules(counts: Tally) -> Rules:
    """The owner's call (13 Dec): every letter, light tier included, gets the
    minutes guess (`minutes_quiz()` scales the slider to the mentor's own
    minutes) and the all-time counts; the app hides a zero months figure."""
    return Rules(
        minutes_guess=True,
        day_guess=counts.sessions >= DAY_GUESS_SESSIONS and max(counts.weekdays) >= DAY_GUESS_TOP,
        month_view="calendar" if counts.active_months <= CALENDAR_AT_MOST else "bars",
        mentees_view="cards" if counts.mentees <= CARDS_AT_MOST else "icons",
        show_all_time_mentees=True,
        show_all_time_sessions=True,
        travel=travel(counts.minutes),
    )


@dataclass(frozen=True, slots=True)
class WrapDoc:
    """Everything the handoff computes for one mentor's letter."""

    tier: Tier
    #: ``None`` for a light mentor with no mapped topic: no reveal.
    archetype: Archetype | None
    stamps: list[Badge]
    rules: Rules


def wrap_doc(
    counts: Tally,
    *,
    ranked: Archetype | None,
    approved_year: int,
    edition_year: int,
) -> WrapDoc:
    """``ranked``: the mentor's archetype among the audience's active mentors
    (`archetypes`), which an active mentor always has."""
    level = tier(counts)
    return WrapDoc(
        tier=level,
        archetype=ranked if level == "active" else light_archetype(counts),
        stamps=stamps(counts, approved_year, edition_year),
        rules=rules(counts),
    )
