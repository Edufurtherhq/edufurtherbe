"""Minutes delivered against the 2027 targets (decision 383)."""

from __future__ import annotations

import datetime as dt

import pytest

from app.domain import analytics_minutes as m


@pytest.mark.parametrize(
    ("day", "label", "first", "last"),
    [
        (dt.date(2027, 1, 1), "2027-Q1", dt.date(2027, 1, 1), dt.date(2027, 3, 31)),
        (dt.date(2027, 3, 31), "2027-Q1", dt.date(2027, 1, 1), dt.date(2027, 3, 31)),
        (dt.date(2027, 4, 1), "2027-Q2", dt.date(2027, 4, 1), dt.date(2027, 6, 30)),
        (dt.date(2027, 8, 15), "2027-Q3", dt.date(2027, 7, 1), dt.date(2027, 9, 30)),
        (dt.date(2026, 12, 31), "2026-Q4", dt.date(2026, 10, 1), dt.date(2026, 12, 31)),
    ],
)
def test_quarter_of_a_day(day: dt.date, label: str, first: dt.date, last: dt.date) -> None:
    quarter = m.quarter_of(day)
    assert (quarter.label, quarter.first, quarter.last) == (label, first, last)


def test_the_2027_targets_add_up_to_a_hundred_thousand() -> None:
    assert m.MINUTES_TARGETS[2027] == (8_000, 17_000, 30_000, 45_000)
    assert m.year_target(2027) == 100_000


def test_a_year_without_targets_has_none() -> None:
    assert m.quarter_target(m.quarter_of(dt.date(2026, 12, 1))) is None
    assert m.year_target(2026) is None


def test_expected_is_the_target_pro_rata_by_whole_days() -> None:
    # Q1 2027 is 90 days; 30 days in is a third of 15,000.
    q1 = m.quarter_of(dt.date(2027, 1, 30))
    assert m.pace(q1.first, q1.last, 15_000, delivered=4_000, through=dt.date(2027, 1, 30)) == (
        m.Pace(target=15_000, delivered=4_000, expected_by_now=5_000, on_pace=False)
    )
    assert m.pace(q1.first, q1.last, 15_000, delivered=5_000, through=dt.date(2027, 1, 30)) == (
        m.Pace(target=15_000, delivered=5_000, expected_by_now=5_000, on_pace=True)
    )


def test_the_last_day_expects_the_whole_target() -> None:
    q1 = m.quarter_of(dt.date(2027, 3, 31))
    assert m.pace(q1.first, q1.last, 15_000, delivered=0, through=q1.last).expected_by_now == 15_000


def test_expected_rounds_down_to_whole_minutes() -> None:
    # One day of 90 is 166.67 minutes of 15,000.
    q1 = m.quarter_of(dt.date(2027, 1, 1))
    assert m.pace(q1.first, q1.last, 15_000, delivered=0, through=q1.first).expected_by_now == 166


def test_no_target_leaves_only_what_was_delivered() -> None:
    q4 = m.quarter_of(dt.date(2026, 11, 1))
    assert m.pace(q4.first, q4.last, None, delivered=900, through=dt.date(2026, 11, 1)) == (
        m.Pace(target=None, delivered=900, expected_by_now=None, on_pace=None)
    )


def test_standing_through_a_day_in_2027() -> None:
    """31 January: 31 of Q1's 90 days. The year expects only what Q1 does so
    far, since the plan is back-loaded, not 31/365 of 100,000."""
    quarter, year = m.standing(dt.date(2027, 1, 31), quarter_delivered=2_800, year_delivered=2_800)
    assert quarter.quarter.label == "2027-Q1"
    assert quarter.pace == m.Pace(
        target=8_000, delivered=2_800, expected_by_now=2_755, on_pace=True
    )
    assert year.year == 2027
    assert year.pace == m.Pace(target=100_000, delivered=2_800, expected_by_now=2_755, on_pace=True)


def test_the_year_expects_the_quarters_before_and_this_one_pro_rata() -> None:
    """The strategy's check: under 25,000 minutes by 30 June is off track."""
    _, june = m.standing(dt.date(2027, 6, 30), quarter_delivered=16_000, year_delivered=24_999)
    assert june.pace == m.Pace(
        target=100_000, delivered=24_999, expected_by_now=25_000, on_pace=False
    )
    # 15 August: Q1 and Q2 whole (25,000), plus 46 of Q3's 92 days of 30,000.
    _, august = m.standing(dt.date(2027, 8, 15), quarter_delivered=0, year_delivered=0)
    assert august.pace.expected_by_now == 25_000 + 15_000
    _, last = m.standing(dt.date(2027, 12, 31), quarter_delivered=0, year_delivered=0)
    assert last.pace.expected_by_now == 100_000


def test_standing_windows_start_with_the_quarter_and_the_year() -> None:
    quarter, year = m.to_date(dt.date(2027, 5, 9))
    assert quarter == (dt.date(2027, 4, 1), dt.date(2027, 5, 10))
    assert year == (dt.date(2027, 1, 1), dt.date(2027, 5, 10))


def test_the_response_carries_a_2027_target_and_its_pace() -> None:
    """2027 cannot be asked for over HTTP before 2027, so the mapping of real
    targets is checked here."""
    from app.api.schemas.admin_analytics import MinutesRead
    from app.domain.analytics import Metric, SeriesPoint

    quarter, year = m.standing(dt.date(2027, 1, 31), quarter_delivered=2_800, year_delivered=2_800)
    body = MinutesRead.of(
        m.Minutes(
            delivered=Metric(value=1_200, previous=900),
            series=[SeriesPoint(start=dt.date(2027, 1, 25), value=1_200, previous=900)],
            quarter=quarter,
            year=year,
        )
    ).model_dump(mode="json")
    assert body == {
        "delivered": {"value": 1_200, "previous": 900},
        "series": [{"start": "2027-01-25", "value": 1_200, "previous": 900}],
        "quarter": {
            "label": "2027-Q1",
            "first": "2027-01-01",
            "last": "2027-03-31",
            "target": 8_000,
            "delivered": 2_800,
            "expected_by_now": 2_755,
            "on_pace": True,
        },
        "year": {
            "year": 2027,
            "target": 100_000,
            "delivered": 2_800,
            "expected_by_now": 2_755,
            "on_pace": True,
        },
    }
