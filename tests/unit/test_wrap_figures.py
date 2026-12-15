"""A mentor's year-end wrap figures, from their held sessions (decision 379)."""

import datetime as dt
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest

from app.domain.wrap_figures import (
    Held,
    TopTopic,
    WrittenReview,
    canonical_bookings,
    canonical_shares,
    comparison,
    goal_starts,
    minutes_quiz,
    months_between,
    share_pct,
    shown_reviews,
    tally,
    top_topic,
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


def test_the_favourite_day_s_tie_takes_the_latest_tied_session_s_day() -> None:
    rows = [
        held(A, "2026-02-02T10:00:00+00:00"),  # Monday
        held(B, "2026-05-06T10:00:00+00:00"),  # Wednesday, the latest
        held(C, "2026-03-02T10:00:00+00:00"),  # Monday
        held(C, "2026-02-04T10:00:00+00:00"),  # Wednesday
    ]

    assert tally(rows, ZoneInfo("UTC")).favourite_day == 3
    assert tally(rows[:1] + rows[2:], ZoneInfo("UTC")).favourite_day == 1


def test_canonical_topics_merge_school_and_program_and_count_a_session_once() -> None:
    rows = [
        held(A, "2026-03-02T10:00:00+00:00", topics=("school-selection", "program-selection")),
        held(B, "2026-03-03T10:00:00+00:00", topics=("program-selection",)),
        held(C, "2026-03-04T10:00:00+00:00", topics=("document-preparation",)),
        held(C, "2026-03-05T10:00:00+00:00", topics=("general-guidance",)),
    ]

    t = tally(rows, LAGOS)

    assert t.canonical_counts == {"school-program-selection": 2, "document-preparation": 1}
    assert t.with_canonical == 3
    assert t.family_counts == {"pathfinder": 2, "wordsmith": 1}
    assert t.latest_families == {"wordsmith"}
    assert top_topic(t) == TopTopic("school-program-selection", "School and program selection", 2)


# Gbenga's shape: 2 completed each, the quiz order would pick Document preparation.
TIED = [
    held(A, "2026-03-02T10:00:00+00:00", topics=("scholarships-financial-aid",)),
    held(B, "2026-03-03T10:00:00+00:00", topics=("document-preparation",)),
    held(A, "2026-03-04T10:00:00+00:00", topics=("scholarships-financial-aid",)),
    held(B, "2026-03-05T10:00:00+00:00", topics=("document-preparation",)),
]
SCHOLARSHIPS = TopTopic("scholarships-financial-aid", "Scholarships and financial aid", 2)
DOCUMENTS = TopTopic("document-preparation", "Document preparation", 2)


def test_a_top_topic_tie_goes_to_more_bookings_of_any_outcome() -> None:
    booked = canonical_bookings(
        [("scholarships-financial-aid",)] * 3 + [("document-preparation",)] * 2
    )

    assert booked == {"scholarships-financial-aid": 3, "document-preparation": 2}
    assert top_topic(tally(TIED, LAGOS), booked) == SCHOLARSHIPS


def test_a_tie_on_bookings_too_goes_to_the_more_recent_session() -> None:
    even = {"scholarships-financial-aid": 2, "document-preparation": 2}

    assert top_topic(tally(TIED, LAGOS), even) == DOCUMENTS  # 5 March
    assert top_topic(tally(TIED[:3], LAGOS)) == SCHOLARSHIPS  # 2 vs 1, no tie


def test_more_completed_sessions_win_whatever_the_bookings() -> None:
    rows = [*TIED, held(C, "2026-03-01T10:00:00+00:00", topics=("document-preparation",))]

    assert top_topic(tally(rows, LAGOS), {"scholarships-financial-aid": 9}) == TopTopic(
        "document-preparation", "Document preparation", 3
    )
    assert top_topic(tally([held(A, "2026-03-02T10:00:00+00:00")], LAGOS)) is None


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
    ("minutes", "active", "unit", "count"),
    # Owner, 15 Dec: by tier, not minutes; a count rounds half up (135 / 90 = 1.5).
    [(2490, True, 90, 28), (510, True, 90, 6), (135, True, 90, 2), (377, False, 50, 8),
     (2000, False, 50, 40), (125, False, 50, 3)],
)  # fmt: skip
def test_the_comparison_is_lectures_for_an_active_mentor_else_class_periods(
    minutes: int, active: bool, unit: int, count: int
) -> None:
    got = comparison(minutes, active=active)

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


def _review(rid: str, words: int, day: int = 1) -> WrittenReview:
    return WrittenReview(
        id=rid,
        text=" ".join(["good"] * words),
        stars=5.0,
        written_on=dt.date(2026, 3, day),
        mentee_first_name="Ada",
    )


# Newest first, as `written_reviews` reads them.
POOL = [
    _review("a", 1, 9),
    _review("b", 6, 8),
    _review("c", 5, 7),
    _review("d", 12, 6),
    _review("e", 20, 5),
    _review("f", 8, 4),
]


def test_unpicked_reviews_are_the_newest_four_of_six_words_or_more() -> None:
    # "a" (one word, like "Everything") and "c" (five) say too little to show.
    assert [r.id for r in shown_reviews(POOL)] == ["b", "d", "e", "f"]


def test_the_team_s_picks_are_shown_in_their_order_even_short_ones() -> None:
    assert [r.id for r in shown_reviews(POOL, ["e", "a", "f"])] == ["e", "a", "f"]


def test_at_most_four_picks_are_shown_and_a_pick_not_written_is_skipped() -> None:
    picks = ["zz", "f", "e", "d", "b", "a"]

    assert [r.id for r in shown_reviews(POOL, picks)] == ["f", "e", "d", "b"]


def test_no_review_worth_showing_shows_none() -> None:
    assert shown_reviews([_review("a", 1), _review("c", 5)]) == []


def test_the_letter_s_topics_are_canonical_and_the_first_is_the_top_topic() -> None:
    """Frontend, 15 Dec: school and program selection merge, so 2 + 1 beats
    document preparation's 2 as one topic, and the page cannot disagree."""
    rows = [
        held(A, "2026-03-02T10:00:00+00:00", topics=("school-selection",)),
        held(A, "2026-03-03T10:00:00+00:00", topics=("school-selection",)),
        held(B, "2026-03-04T10:00:00+00:00", topics=("program-selection",)),
        held(C, "2026-03-05T10:00:00+00:00", topics=("document-preparation",)),
        held(C, "2026-03-06T10:00:00+00:00", topics=("document-preparation",)),
    ]
    t = tally(rows, LAGOS)

    shares = canonical_shares(t)

    assert [(s.slug, s.display_name, s.pct) for s in shares] == [
        ("school-program-selection", "School and program selection", 60),
        ("document-preparation", "Document preparation", 40),
    ]
    assert (top := top_topic(t)) is not None and shares[0].slug == top.key
    # A tie follows the same tie-break as the top topic.
    tied = canonical_shares(tally(TIED, LAGOS), {"scholarships-financial-aid": 3})
    assert tied[0].slug == SCHOLARSHIPS.key
    assert canonical_shares(tally([held(A, "2026-03-02T10:00:00+00:00")], LAGOS)) == []
