"""Minutes delivered, the admin Analytics lead number (decision 383).

**What counts is decision 281's rule, never a second one**: the minutes of a
completed session are the longer of booked and measured
(`session_stats.counted_minutes`), over the sessions `north_star.completed`
counts. This module holds only the targets and the pace arithmetic.

**Pace is the target pro rata by whole days within a quarter**: the quarter's
target times the days from its first day through the window's last day, over
the quarter's days, rounded down. **The year follows its quarters**, since the
plan is back-loaded (75,000 of 100,000 in Q3 and Q4): it expects every earlier
quarter's whole target plus this quarter's pro rata, so 30 June expects
25,000, the strategy's own check. The quarter and the year are those holding
the window's last day, in the viewer's zone, like every window on the page. A
year with no targets has no pace, only what was delivered.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from app.domain.analytics import Metric, SeriesPoint
from app.domain.mentor_stats import DaySpan

#: Minutes to deliver in each quarter (not running totals), Q1 first
#: (EduFurther strategy, 2027 direction, "Quarterly targets"; owner,
#: 2026-12-17). A new year's targets are a new entry.
MINUTES_TARGETS: Mapping[int, tuple[int, int, int, int]] = MappingProxyType(
    {2027: (8_000, 17_000, 30_000, 45_000)}
)


@dataclass(frozen=True, slots=True)
class Quarter:
    year: int
    number: int
    first: dt.date
    last: dt.date

    @property
    def label(self) -> str:
        return f"{self.year}-Q{self.number}"


def quarter_of(day: dt.date) -> Quarter:
    """The calendar quarter ``day`` falls in."""
    number = (day.month - 1) // 3 + 1
    first = dt.date(day.year, 3 * number - 2, 1)
    after = dt.date(day.year + 1, 1, 1) if number == 4 else dt.date(day.year, 3 * number + 1, 1)
    return Quarter(day.year, number, first, after - dt.timedelta(days=1))


def for_quarter[T](targets: Mapping[int, tuple[T, T, T, T]], quarter: Quarter) -> T | None:
    """``quarter``'s value in a strategy table (a year's four, Q1 first): the
    one lookup every target reads (minutes, no-shows, active mentors); null
    for a year the table does not have."""
    values = targets.get(quarter.year)
    return None if values is None else values[quarter.number - 1]


def quarter_target(quarter: Quarter) -> int | None:
    return for_quarter(MINUTES_TARGETS, quarter)


def year_target(year: int) -> int | None:
    targets = MINUTES_TARGETS.get(year)
    return None if targets is None else sum(targets)


@dataclass(frozen=True, slots=True)
class Pace:
    target: int | None
    delivered: int
    expected_by_now: int | None
    on_pace: bool | None


def _judged(target: int | None, delivered: int, expected: int | None) -> Pace:
    if target is None or expected is None:
        return Pace(target=None, delivered=delivered, expected_by_now=None, on_pace=None)
    return Pace(
        target=target, delivered=delivered, expected_by_now=expected, on_pace=delivered >= expected
    )


def pace(
    first: dt.date, last: dt.date, target: int | None, *, delivered: int, through: dt.date
) -> Pace:
    """``delivered`` from ``first`` through ``through`` against ``target`` over
    ``first`` to ``last``, both inclusive, pro rata by whole days."""
    if target is None:
        return _judged(None, delivered, None)
    elapsed = (through - first).days + 1
    return _judged(target, delivered, target * elapsed // ((last - first).days + 1))


@dataclass(frozen=True, slots=True)
class QuarterPace:
    quarter: Quarter
    pace: Pace


@dataclass(frozen=True, slots=True)
class YearPace:
    year: int
    pace: Pace


@dataclass(frozen=True, slots=True)
class Minutes:
    delivered: Metric
    #: On `north_star.series`' buckets.
    series: list[SeriesPoint]
    quarter: QuarterPace
    year: YearPace


def to_date(through: dt.date) -> tuple[DaySpan, DaySpan]:
    """The quarter and the year holding ``through``, each from its first day
    to the day after ``through``: the days the to-date figures count."""
    after = through + dt.timedelta(days=1)
    return DaySpan(quarter_of(through).first, after), DaySpan(dt.date(through.year, 1, 1), after)


def standing(
    through: dt.date, *, quarter_delivered: int, year_delivered: int
) -> tuple[QuarterPace, YearPace]:
    """The pace of the quarter and the year holding ``through``."""
    quarter = quarter_of(through)
    so_far = pace(
        quarter.first,
        quarter.last,
        quarter_target(quarter),
        delivered=quarter_delivered,
        through=through,
    )
    targets = MINUTES_TARGETS.get(through.year)
    before = None if targets is None else sum(targets[: quarter.number - 1])
    expected = (
        None
        if before is None or so_far.expected_by_now is None
        else before + so_far.expected_by_now
    )
    return (
        QuarterPace(quarter=quarter, pace=so_far),
        YearPace(
            year=through.year,
            pace=_judged(year_target(through.year), year_delivered, expected),
        ),
    )
