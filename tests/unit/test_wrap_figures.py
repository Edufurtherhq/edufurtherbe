"""A mentor's year-end wrap figures, from their held sessions (decision 379)."""

import datetime as dt
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest

from app.domain.wrap_figures import (
    Held,
    comparison,
    goal_starts,
    minutes_quiz,
    months_between,
    share_pct,
    tally,
    top_pct,
    topic_shares,
)

LAGOS = ZoneInfo("Africa/Lagos")
TORONTO = ZoneInfo("America/Toronto")
A, B, C = uuid4(), uuid4(), uuid4()


def held(
    mentee: UUID,
    at: str,
    minutes: int = 60,
    topics: tuple[str, ...] = (),
) -> Held:
    return Held(
        mentee_id=mentee,
        starts_at=dt.datetime.fromisoformat(at),
        minutes=minutes,
        topics=topics,
    )


# --------------------------------------------------------------------------
# Counting
# --------------------------------------------------------------------------


def test_sessions_minutes_mentees_and_those_who_came_back() -> None:
    rows = [
        held(A, "2026-03-02T10:00:00+00:00", 60),
        held(A, "2026-03-09T10:00:00+00:00", 45),
        held(B, "2026-04-01T10:00:00+00:00", 30),
    ]

    t = tally(rows, LAGOS)

    assert (t.sessions, t.minutes, t.mentees, t.returning) == (3, 135, 2, 1)


def test_months_and_weekdays_are_counted_in_the_mentor_s_own_time_zone() -> None:
    # 23:30 UTC on Tue 31 March is already Wed 1 April in Lagos (UTC+1),
    # and still Tue 31 March in Toronto.
    rows = [held(A, "2026-03-31T23:30:00+00:00")]

    lagos, toronto = tally(rows, LAGOS), tally(rows, TORONTO)

    assert lagos.months[3] == 1 and lagos.weekdays[2] == 1
    assert toronto.months[2] == 1 and toronto.weekdays[1] == 1
    assert len(lagos.months) == 12 and len(lagos.weekdays) == 7


def test_the_busiest_month_and_favourite_day_take_the_earlier_on_a_tie() -> None:
    rows = [
        held(A, "2026-02-02T10:00:00+00:00"),  # Monday, February
        held(B, "2026-05-06T10:00:00+00:00"),  # Wednesday, May
        held(C, "2026-05-07T10:00:00+00:00"),  # Thursday, May
        held(C, "2026-02-04T10:00:00+00:00"),  # Wednesday, February
    ]

    t = tally(rows, ZoneInfo("UTC"))

    assert t.busiest_month == 2
    assert t.active_months == 2
    assert t.favourite_day == 3
    assert t.favourite_day_pct == 50


# --------------------------------------------------------------------------
# Topics
# --------------------------------------------------------------------------

NAMES = {
    "document-preparation": "Document preparation",
    "test-preparation": "Test prep",
    "school-selection": "School selection",
}
ORDER = list(NAMES)


def test_topics_are_shares_of_the_sessions_that_have_one() -> None:
    rows = [
        held(A, "2026-01-05T10:00:00+00:00", topics=("document-preparation",)),
        held(A, "2026-01-06T10:00:00+00:00", topics=("document-preparation",)),
        held(B, "2026-01-07T10:00:00+00:00", topics=("test-preparation",)),
        held(B, "2026-01-08T10:00:00+00:00"),  # no topic: left out
    ]

    shares = topic_shares(tally(rows, LAGOS), NAMES, ORDER)

    assert [(s.slug, s.pct) for s in shares] == [
        ("document-preparation", 67),
        ("test-preparation", 33),
    ]
    assert shares[0].display_name == "Document preparation"


def test_a_tie_follows_the_platform_s_order_and_at_most_five_show() -> None:
    slugs = [f"t{i}" for i in range(7)]
    rows = [held(A, f"2026-01-0{i + 1}T10:00:00+00:00", topics=(s,)) for i, s in enumerate(slugs)]
    names = {s: s.upper() for s in slugs}

    shares = topic_shares(tally(rows, LAGOS), names, list(reversed(slugs)))

    assert [s.slug for s in shares] == ["t6", "t5", "t4", "t3", "t2"]


def test_no_topic_at_all_gives_no_shares() -> None:
    assert topic_shares(tally([held(A, "2026-01-05T10:00:00+00:00")], LAGOS), NAMES, ORDER) == []


# --------------------------------------------------------------------------
# Share and top
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mine", "everyone", "expected"),
    [(2160, 6435, 33.6), (50, 1000, 5.0), (49, 1000, None), (0, 0, None)],
)
def test_the_share_has_one_decimal_and_hides_under_five_percent(
    mine: int, everyone: int, expected: float | None
) -> None:
    assert share_pct(mine, everyone) == expected


def test_top_percent_is_shown_only_inside_the_top_ten() -> None:
    minutes = {uuid4(): m for m in range(100, 1800, 100)}  # 17 mentors
    ranked = sorted(minutes, key=minutes.__getitem__, reverse=True)

    assert top_pct(ranked[0], minutes) == 6  # 1 of 17
    assert top_pct(ranked[1], minutes) is None  # 2 of 17 is 12%


def test_exactly_ten_percent_is_still_the_top_ten() -> None:
    minutes = {uuid4(): m for m in range(100, 1100, 100)}  # 10 mentors
    best = max(minutes, key=minutes.__getitem__)

    assert top_pct(best, minutes) == 10


def test_mentors_on_equal_minutes_share_the_better_rank() -> None:
    first, second = uuid4(), uuid4()
    minutes = {first: 500, second: 500, **{uuid4(): 10 for _ in range(18)}}

    assert top_pct(first, minutes) == top_pct(second, minutes) == 5


# --------------------------------------------------------------------------
# The minutes quiz, its comparison, goals and months (founder, 10 Dec)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("real", "expected"),
    [
        # The PRD's two worked examples, Goodness and Muhammad.
        (2160, (0, 3300, 50, 1650, 216)),
        (150, (0, 250, 10, 130, 15)),
        # A light year: tolerance never under 10, max never under one step.
        (20, (0, 50, 10, 30, 10)),
        # A max of exactly 1,000 still steps by 10.
        (650, (0, 1000, 10, 500, 65)),
    ],
)
def test_the_minutes_quiz_follows_the_founder_s_rules(
    real: int, expected: tuple[int, int, int, int, int]
) -> None:
    quiz = minutes_quiz(real)

    assert (quiz.min, quiz.max, quiz.step, quiz.start, quiz.tolerance) == expected


@pytest.mark.parametrize(
    ("minutes", "unit", "count"),
    [(2160, 90, 24), (1000, 90, 11), (999, 45, 22), (150, 45, 3)],
)
def test_the_comparison_is_lectures_from_a_thousand_minutes_else_class_periods(
    minutes: int, unit: int, count: int
) -> None:
    got = comparison(minutes)

    assert (got.unit_minutes, got.count) == (unit, count)


def test_goals_start_twenty_percent_up_inside_their_limits() -> None:
    goals = goal_starts(mentees=21, minutes=2160, sessions=36)

    assert (goals.mentees, goals.hours, goals.sessions) == (26, 44, 44)
    tiny = goal_starts(mentees=1, minutes=30, sessions=1)
    assert (tiny.mentees, tiny.hours, tiny.sessions) == (2, 5, 2)
    huge = goal_starts(mentees=500, minutes=60_000, sessions=900)
    assert (huge.mentees, huge.hours, huge.sessions) == (200, 500, 300)


@pytest.mark.parametrize(
    ("since", "until", "months"),
    [
        ("2024-09-13", "2026-12-18", 27),
        ("2026-12-01", "2026-12-18", 0),
        ("2026-01-31", "2026-02-28", 0),
        ("2026-01-31", "2026-03-01", 1),
        ("2026-01-13", "2026-02-13", 1),
    ],
)
def test_months_on_the_platform_count_whole_months(since: str, until: str, months: int) -> None:
    def day(text: str) -> dt.datetime:
        return dt.datetime.fromisoformat(f"{text}T12:00:00+00:00")

    assert months_between(day(since), day(until)) == months
