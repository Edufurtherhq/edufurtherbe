"""The designer's handoff rules: tier, archetype, badges, travel and slide
rules (decision 379, owner 12 Dec)."""

from __future__ import annotations

import datetime as dt
from fractions import Fraction
from uuid import UUID, uuid4

import pytest

from app.domain.wrap_badges import (
    ALL_ROUNDER,
    ANCHOR,
    PATHFINDER_ARCHETYPE,
    STEADY_HAND,
    TRUSTED_GUIDE,
    WORDSMITH_ARCHETYPE,
    Standing,
    Travel,
    activity_badge,
    archetypes,
    day_badge,
    joining_badge,
    light_archetype,
    rules,
    stamps,
    standing,
    tier,
    travel,
    wrap_doc,
)
from app.domain.wrap_figures import Tally


def counts(**given: object) -> Tally:
    base: dict[str, object] = {
        "sessions": 12,
        "minutes": 720,
        "mentees": 6,
        "returning": 2,
        "months": [1] * 12,
        "weekdays": [3, 2, 2, 2, 1, 1, 1],
    }
    return Tally(**(base | given))


# --------------------------------------------------------------------------
# Tier and archetype
# --------------------------------------------------------------------------


def test_eleven_sessions_is_active_ten_is_light() -> None:
    assert tier(counts(sessions=11)) == "active"
    assert tier(counts(sessions=10)) == "light"


def test_each_metric_ranks_only_the_eligible() -> None:
    s = standing(
        counts(
            mentees=4,
            canonical_counts={"a": 2, "b": 2},
            with_canonical=4,
        )
    )
    assert s.trusted_guide is None and s.all_rounder is None

    s = standing(
        counts(
            mentees=5,
            returning=2,
            canonical_counts={"a": 4, "b": 2, "c": 2},
            with_canonical=8,
        )
    )
    assert s.trusted_guide == Fraction(2, 5)
    assert s.all_rounder == -Fraction(1, 2)
    assert s.anchor == (12, 5)
    assert s.steady_hand == 12


def standings(*rows: Standing) -> dict[UUID, Standing]:
    return {uuid4(): row for row in rows}


def a(
    anchor: int = 12,
    guide: Fraction | None = None,
    months: int = 6,
    rounder: Fraction | None = None,
) -> Standing:
    return Standing((anchor, 0), guide, months, rounder)


def test_the_archetype_is_the_best_rank_with_ties_in_the_doc_s_order() -> None:
    ranked = standings(
        a(anchor=40, months=12),  # first on both: Anchor wins the tie
        a(anchor=30, guide=Fraction(9, 10), months=4),  # first on guide
        a(anchor=20, months=11),  # second on months, third on sessions
        a(anchor=12, months=3, rounder=-Fraction(1, 3)),  # first on rounder
    )
    got = [archetype.key for archetype in archetypes(ranked).values()]

    assert got == ["anchor", "trusted_guide", "steady_hand", "all_rounder"]


def test_competition_ranking_shares_a_place_and_skips_the_next() -> None:
    # Two share first on months; the third on months is third, not second, so
    # its second place on sessions wins.
    ranked = standings(a(anchor=50, months=12), a(anchor=10, months=12), a(anchor=40, months=11))

    assert [x.key for x in archetypes(ranked).values()] == ["anchor", "steady_hand", "anchor"]


def test_mentors_sharing_first_place_are_both_first() -> None:
    # Both first on months; second on sessions loses to that shared first.
    ahead, behind = uuid4(), uuid4()
    ranked = {ahead: a(anchor=50, months=12), behind: a(anchor=40, months=12)}

    assert archetypes(ranked) == {ahead: ANCHOR, behind: STEADY_HAND}


def test_anchor_breaks_a_tie_on_sessions_by_mentees() -> None:
    first, second = uuid4(), uuid4()
    ranked = {
        first: Standing((20, 9), None, 1, None),
        second: Standing((20, 8), None, 12, None),
    }

    assert archetypes(ranked) == {first: ANCHOR, second: STEADY_HAND}


def test_a_light_mentor_is_named_for_the_family_they_did_most() -> None:
    assert light_archetype(counts(family_counts={"wordsmith": 3, "pathfinder": 1})) == (
        WORDSMITH_ARCHETYPE
    )
    assert light_archetype(counts(family_counts={"wordsmith": 1, "pathfinder": 2})) == (
        PATHFINDER_ARCHETYPE
    )


def test_a_family_tie_takes_the_latest_session_s_family_else_pathfinder() -> None:
    tied = {"wordsmith": 2, "pathfinder": 2}

    assert light_archetype(
        counts(family_counts=tied, latest_families=frozenset({"wordsmith"}))
    ) == (WORDSMITH_ARCHETYPE)
    both = frozenset({"wordsmith", "pathfinder"})
    assert light_archetype(counts(family_counts=tied, latest_families=both)) == (
        PATHFINDER_ARCHETYPE
    )
    assert light_archetype(counts(family_counts=tied)) == PATHFINDER_ARCHETYPE


def test_a_light_mentor_with_no_mapped_topic_has_no_archetype() -> None:
    assert light_archetype(counts()) is None


def test_the_doc_takes_the_ranked_archetype_only_when_active() -> None:
    family = {"family_counts": {"wordsmith": 1}}
    active = wrap_doc(counts(**family), ranked=TRUSTED_GUIDE, approved_year=2025, edition_year=2026)
    light = wrap_doc(
        counts(sessions=10, **family),
        ranked=ALL_ROUNDER,
        approved_year=2025,
        edition_year=2026,
    )

    assert (active.tier, active.archetype) == ("active", TRUSTED_GUIDE)
    assert (light.tier, light.archetype) == ("light", WORDSMITH_ARCHETYPE)
    assert [b.key for b in active.stamps] == ["early_believer", "momentum_maker", "week_opener"]


# --------------------------------------------------------------------------
# Badges
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("approved", "key", "name"),
    [
        (2026, "class_of", "Class of 2026"),
        (2025, "early_believer", "Early Believer"),
        (2024, "founding_mentor", "Founding Mentor"),
        (2021, "founding_mentor", "Founding Mentor"),
    ],
)
def test_the_joining_badge_is_by_approval_year(approved: int, key: str, name: str) -> None:
    badge = joining_badge(approved, 2026)

    assert (badge.key, badge.name, badge.sub, badge.category) == (
        key,
        name,
        f"Joined {approved}",
        "joining",
    )


def on(day: int) -> list[int]:
    """A week of three sessions, all on ISO weekday ``day``."""
    return [3 if n == day else 0 for n in range(1, 8)]


def test_the_badges_carry_the_doc_s_words() -> None:
    assert (
        joining_badge(2026, 2026).line == "You joined this year and made it count from the start."
    )
    midweek = day_badge(3)
    assert midweek.line == (
        "Right in the middle of a busy week, you made time for someone else's future."
    )
    assert midweek.name == "Midweek Ally"


@pytest.mark.parametrize(
    ("day", "key"),
    [
        (1, "week_opener"),
        (2, "midweek_mvp"),
        (3, "midweek_mvp"),
        (4, "midweek_mvp"),
        (5, "friday_finisher"),
        (6, "weekend_hero"),
        (7, "weekend_hero"),
    ],
)
def test_the_day_badge_is_by_favourite_day(day: int, key: str) -> None:
    assert day_badge(day).key == key


def months(**by_month: int) -> list[int]:
    names = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
    return [by_month.get(name, 0) for name in names]


@pytest.mark.parametrize(
    ("year", "key"),
    [
        (months(jan=3, may=1), "first_light"),
        (months(jun=2, dec=1), "mid_year_mover"),
        (months(dec=1), "momentum_maker"),  # December is Aug-Dec
        (months(jan=1, feb=1, may=2), "mid_year_mover"),  # tie: the busier month's
        # Tie on both: the period holding the busiest month (the earlier on a
        # tie), so Segun's Jan, Jun and Sep is not "saved for last".
        (months(jan=1, aug=1), "first_light"),
        (months(jan=1, jun=1, sep=1), "first_light"),
        (months(jun=1, sep=2, oct=1, feb=2, mar=1), "first_light"),
        (months(jan=2, may=1, jun=1), "first_light"),
    ],
)
def test_the_activity_badge_is_the_busiest_period(year: list[int], key: str) -> None:
    assert activity_badge(year).key == key


def test_period_labels_use_an_en_dash() -> None:
    assert activity_badge(months(dec=1)).sub == "Aug\u2013Dec"
    midweek = day_badge(2)
    assert midweek.sub == "Tue\u2013Thu"


# --------------------------------------------------------------------------
# Travel and slide rules
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("minutes", "expected"),
    [
        (119, None),
        (120, Travel("lagos_accra", 2, almost=False)),
        (150, Travel("lagos_accra", 3, almost=True)),  # 2.5 rounds up
        (179, Travel("lagos_accra", 3, almost=True)),
        (180, Travel("lagos_london", 1, almost=True)),  # 0.46 is never 0 trips
        (780, Travel("lagos_london", 2, almost=False)),
        (1200, Travel("lagos_london", 3, almost=False)),  # 3.08
        (1201, Travel("round_trip", 2, almost=True)),  # 1.54
        (2340, Travel("round_trip", 3, almost=False)),
    ],
)
def test_travel_picks_a_route_by_hours_and_rounds_trips(
    minutes: int, expected: Travel | None
) -> None:
    assert travel(minutes) == expected


def test_every_letter_gets_the_guess_and_all_time_and_views_turn_at_thresholds() -> None:
    light = rules(
        counts(sessions=2, mentees=6, months=months(jan=1, feb=1), weekdays=[2, 0, 0, 0, 0, 0, 0])
    )
    busy = rules(counts(mentees=7, months=months(jan=1, feb=1, mar=1, apr=1, may=1)))

    assert (light.minutes_guess, light.day_guess) == (True, True)
    assert (light.month_view, light.mentees_view) == ("calendar", "cards")
    assert (light.show_all_time_mentees, light.show_all_time_sessions) == (True, True)
    assert (busy.minutes_guess, busy.day_guess) == (True, True)
    assert (busy.month_view, busy.mentees_view) == ("bars", "icons")
    assert (busy.show_all_time_mentees, busy.show_all_time_sessions) == (True, True)


def test_every_mentor_with_a_session_guesses_the_day() -> None:
    """Owner, 17 Dec: no minimum, ties included."""
    assert rules(counts(sessions=1, weekdays=[0, 0, 0, 0, 0, 0, 1])).day_guess
    assert rules(counts(sessions=3, weekdays=[1, 1, 1, 0, 0, 0, 0])).day_guess
    assert not rules(counts(sessions=0, weekdays=[0] * 7)).day_guess


def test_the_four_month_calendar_and_six_mentee_cards_are_inclusive() -> None:
    four = rules(counts(months=months(jan=1, feb=1, mar=1, apr=1), mentees=6))

    assert (four.month_view, four.mentees_view) == ("calendar", "cards")


def test_one_session_earns_the_day_stamp() -> None:
    """Owner, 17 Dec: one session on a Sunday is a Weekend Hero."""
    year = counts(sessions=1, weekdays=[0, 0, 0, 0, 0, 0, 1])

    assert [b.key for b in stamps(year, 2025, 2026)][2:] == ["weekend_hero"]


def test_a_tie_across_two_stamps_follows_the_most_recent_session_s_day() -> None:
    """Wednesday and Saturday level, the latest session a Saturday: the stamp
    is the one `Tally.favourite_day` names, so tile and stamp agree."""
    year = counts(
        sessions=4,
        weekdays=[0, 0, 2, 0, 0, 2, 0],
        session_days=(
            dt.date(2026, 3, 4),
            dt.date(2026, 3, 7),
            dt.date(2026, 4, 1),
            dt.date(2026, 4, 4),
        ),
    )

    assert year.favourite_day == 6
    assert [b.key for b in stamps(year, 2025, 2026)][2] == "weekend_hero"


def test_a_year_without_sessions_has_no_day_stamp() -> None:
    year = counts(sessions=0, weekdays=[0] * 7)

    assert [b.category for b in stamps(year, 2025, 2026)] == ["joining", "activity"]


@pytest.mark.parametrize(
    ("weekdays", "key"),
    [
        ([0, 0, 0, 0, 0, 9, 9], "weekend_hero"),  # Saturday and Sunday tied: both weekend
        ([0, 2, 2, 0, 0, 0, 0], "midweek_mvp"),  # Tuesday and Wednesday tied: both midweek
    ],
)
def test_a_tie_whose_days_earn_one_stamp_earns_it(weekdays: list[int], key: str) -> None:
    year = counts(sessions=sum(weekdays), weekdays=weekdays)

    assert [b.key for b in stamps(year, 2025, 2026)][2:] == [key]
