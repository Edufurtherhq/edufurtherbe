"""Supply's delivering mentors (decision 386): the pure arithmetic."""

from __future__ import annotations

import datetime as dt

from app.domain.analytics import SupplyPlace, by_need, neediest
from app.domain.analytics_delivery import missed_target
from app.domain.analytics_mentors import (
    ACTIVE_MENTOR_TARGETS,
    active_quarter,
    per_mentor,
    top_share,
)
from app.domain.analytics_minutes import MINUTES_TARGETS, for_quarter, quarter_of


def test_one_lookup_reads_every_strategy_table_by_quarter() -> None:
    q3 = quarter_of(dt.date(2027, 8, 1))
    assert for_quarter(ACTIVE_MENTOR_TARGETS, q3) == 60
    assert for_quarter(MINUTES_TARGETS, q3) == 30_000
    assert for_quarter(ACTIVE_MENTOR_TARGETS, quarter_of(dt.date(2026, 8, 1))) is None
    # The no-show target reads through the same lookup.
    assert missed_target(dt.date(2027, 8, 1)) == 27.0


def test_active_mentor_targets_are_the_strategy_s() -> None:
    assert ACTIVE_MENTOR_TARGETS[2027] == (25, 40, 60, 80)


def test_top_share_is_the_ten_biggest_over_all_minutes() -> None:
    minutes = [100] * 10 + [50, 50]
    assert top_share(minutes) == round(100 * 1000 / 1100, 1)
    # Order does not matter; ten or fewer is everything.
    assert top_share([5, 30, 15]) == 100.0
    assert top_share([]) is None
    # Halves round up, as `rate` does: the top ten hold 530 of 800, 66.25%.
    assert top_share([53] * 15 + [5]) == 66.3
    assert top_share([0, 0]) is None


def test_per_mentor_is_one_decimal_and_null_without_mentors() -> None:
    assert per_mentor(7, 3) == 2.3
    # Halves round up, as every other analytics figure does (`ratio`).
    assert per_mentor(5, 4) == 1.3
    assert per_mentor(0, 0) is None


def test_active_quarter_reached_against_target() -> None:
    q1 = quarter_of(dt.date(2027, 2, 1))
    assert active_quarter(q1, 25).reached is True
    assert active_quarter(q1, 24).reached is False
    assert active_quarter(q1, 24).target == 25
    none = active_quarter(quarter_of(dt.date(2026, 11, 1)), 9)
    assert (none.target, none.reached, none.active) == (None, None, 9)


def test_by_need_orders_everything_and_neediest_is_its_head() -> None:
    places = [
        SupplyPlace(key=str(n), name=f"p{n}", mentees=n, bookable_mentors=1) for n in range(1, 8)
    ]
    ordered = by_need(places)
    assert [p.mentees for p in ordered] == [7, 6, 5, 4, 3, 2, 1]
    assert neediest(places) == ordered[:5]
