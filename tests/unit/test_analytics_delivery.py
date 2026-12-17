"""Delivery rate and who missed (decision 384)."""

from __future__ import annotations

import datetime as dt

import pytest

from app.domain import analytics_delivery as d


@pytest.mark.parametrize(
    ("day", "target"),
    [
        (dt.date(2027, 2, 1), 35.0),
        (dt.date(2027, 5, 1), 30.0),
        (dt.date(2027, 8, 1), 27.0),
        (dt.date(2027, 12, 31), 25.0),
        (dt.date(2026, 12, 31), None),
    ],
)
def test_the_missed_target_is_the_quarters(day: dt.date, target: float | None) -> None:
    assert d.missed_target(day) == target


def test_off_target_is_a_missed_share_above_the_target() -> None:
    # 6 of 10 delivered: 40% missed, over 35.
    assert d.off_target(delivered=6, due=10, target=35.0) is True
    # 65% delivered: 35% missed is on the line, not over it.
    assert d.off_target(delivered=13, due=20, target=35.0) is False
    assert d.off_target(delivered=0, due=0, target=35.0) is None
    assert d.off_target(delivered=1, due=10, target=None) is None


def test_the_alert_needs_enough_sessions_and_a_target() -> None:
    today = dt.date(2027, 3, 10)
    alert = d.delivery_rate_alert(delivered=5, due=10, today=today)
    assert alert is not None
    assert alert.key == "delivery_off_target"
    assert alert.link is not None and alert.link.tab == "sessions"
    assert alert.raised_at == dt.datetime(2027, 3, 10, tzinfo=dt.UTC)
    assert "5 of 10" in alert.body and "35%" in alert.body
    # Too few to judge, on target, or no target that year: no alert.
    assert d.delivery_rate_alert(delivered=0, due=d.ALERT_MIN_DUE - 1, today=today) is None
    assert d.delivery_rate_alert(delivered=7, due=10, today=today) is None
    assert d.delivery_rate_alert(delivered=0, due=50, today=dt.date(2026, 12, 20)) is None


def test_the_alert_reads_the_seven_days_before_today() -> None:
    week = d.alert_week(dt.date(2027, 3, 10))
    assert (week.first, week.last, week.tz) == (dt.date(2027, 3, 3), dt.date(2027, 3, 9), "UTC")
