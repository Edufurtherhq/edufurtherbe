"""Minutes delivered, the admin Analytics lead number (decision 383).

**What counts is decision 281's rule, never a second one**: the minutes of a
completed session are the longer of booked and measured
(`session_stats.counted_minutes`), over the sessions `north_star.completed`
counts. This module holds only the targets and the pace arithmetic.

**Pace is the target pro rata by whole days**: a quarter's target times the days
from its first day through the window's last day, over the quarter's days,
rounded down. The quarter and the year are those holding the window's last
day, in the viewer's zone, like every window on the page. A year with no
targets has no pace, only what was delivered.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from app.domain.analytics import Metric, SeriesPoint

#: Minutes to deliver each quarter, Q1 first (EduFurther strategy, 2027
#: direction; owner, 2026-12-17). A new year's targets are a new entry.
MINUTES_TARGETS: Mapping[int, tuple[int, int, int, int]] = MappingProxyType(
    {2027: (15_000, 20_000, 28_000, 37_000)}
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


def quarter_target(quarter: Quarter) -> int | None:
    targets = MINUTES_TARGETS.get(quarter.year)
    return None if targets is None else targets[quarter.number - 1]


def year_target(year: int) -> int | None:
    targets = MINUTES_TARGETS.get(year)
    return None if targets is None else sum(targets)


@dataclass(frozen=True, slots=True)
class Pace:
    target: int | None
    delivered: int
    expected_by_now: int | None
    on_pace: bool | None


def pace(
    first: dt.date, last: dt.date, target: int | None, *, delivered: int, through: dt.date
) -> Pace:
    """``delivered`` from ``first`` through ``through`` against ``target`` over
    ``first`` to ``last``, both inclusive."""
    if target is None:
        return Pace(target=None, delivered=delivered, expected_by_now=None, on_pace=None)
    elapsed = (through - first).days + 1
    expected = target * elapsed // ((last - first).days + 1)
    return Pace(
        target=target,
        delivered=delivered,
        expected_by_now=expected,
        on_pace=delivered >= expected,
    )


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


def to_date(through: dt.date) -> tuple[tuple[dt.date, dt.date], tuple[dt.date, dt.date]]:
    """The quarter and the year holding ``through``, each from its first day
    to the day after ``through``: the days the to-date figures count."""
    after = through + dt.timedelta(days=1)
    return (quarter_of(through).first, after), (dt.date(through.year, 1, 1), after)


def standing(
    through: dt.date, *, quarter_delivered: int, year_delivered: int
) -> tuple[QuarterPace, YearPace]:
    """The pace of the quarter and the year holding ``through``."""
    quarter = quarter_of(through)
    year_first, year_last = dt.date(through.year, 1, 1), dt.date(through.year, 12, 31)
    return (
        QuarterPace(
            quarter=quarter,
            pace=pace(
                quarter.first,
                quarter.last,
                quarter_target(quarter),
                delivered=quarter_delivered,
                through=through,
            ),
        ),
        YearPace(
            year=through.year,
            pace=pace(
                year_first,
                year_last,
                year_target(through.year),
                delivered=year_delivered,
                through=through,
            ),
        ),
    )
