"""Which scenes and carousel pages a mentor's letter has (decision 379,
contract v2 of 12 Dec)."""

import datetime as dt
from dataclasses import replace

import pytest

from app.domain.wrap_badges import ANCHOR, Rules, WrapDoc
from app.domain.wrap_figures import (
    AllTime,
    LetterFigures,
    Rating,
    TopicShare,
    TopTopic,
    WrittenReview,
)
from app.domain.wrap_scenes import carousel_pages, scenes
from app.domain.wraps import effective_flags

REVIEW = WrittenReview(
    id="r1", text="Thank you.", stars=5.0, written_on=dt.date(2026, 3, 2), mentee_first_name="Ada"
)
GOODNESS = LetterFigures(
    sessions=36,
    minutes=2160,
    mentees=21,
    returning=6,
    all_time=AllTime(months=27, mentees=50, sessions=96),
    months=[3, 11, 3, 2, 0, 2, 2, 3, 3, 3, 2, 2],
    active_months=11,
    busiest_month=2,
    favourite_day=3,
    favourite_day_pct=33,
    weekdays=[6, 5, 12, 5, 4, 2, 2],
    share_pct=33.6,
    topics=[TopicShare("document-preparation", "Document preparation", 42)],
    rating=Rating(value=5.0, count=4, all_top=True),
    top_topic=TopTopic("document-preparation", "Document preparation", 15),
    reviews=[REVIEW],
)
#: A light year: four sessions, two mentees, no review, under the share floor.
MUHAMMAD = replace(
    GOODNESS,
    sessions=4,
    mentees=2,
    returning=1,
    months=[0, 0, 0, 0, 1, 0, 0, 0, 2, 1, 0, 0],
    active_months=3,
    share_pct=None,
    rating=None,
    reviews=[],
)
RULES = Rules(
    minutes_guess=True,
    day_guess=True,
    month_view="bars",
    mentees_view="icons",
    show_all_time_mentees=True,
    show_all_time_sessions=True,
    travel=None,
)
ACTIVE = WrapDoc(tier="active", archetype=ANCHOR, stamps=[], rules=RULES)
LIGHT = replace(ACTIVE, tier="light")
FLAGS = effective_flags({})


def test_an_active_year_plays_every_scene_in_the_frontend_s_order() -> None:
    assert scenes(GOODNESS, ACTIVE, FLAGS) == [
        "envelope", "member_since", "contents", "minutes", "reach", "consistency",
        "rhythm", "share", "topics", "reviews", "archetype", "recap", "goals", "letter",
    ]  # fmt: skip


def test_a_light_year_plays_momentum_instead_of_consistency_and_no_share() -> None:
    """Owner, 15 Dec: each tier has its own design."""
    assert scenes(GOODNESS, LIGHT, FLAGS) == [
        "envelope", "member_since", "contents", "minutes", "reach", "momentum",
        "rhythm", "topics", "reviews", "archetype", "recap", "goals", "letter",
    ]  # fmt: skip


def test_returning_stamps_and_rating_are_never_played() -> None:
    for figures in (GOODNESS, MUHAMMAD):
        for doc in (ACTIVE, LIGHT):
            shown = scenes(replace(figures, returning=9), doc, FLAGS)
            assert not {"returning", "stamps", "rating"} & set(shown)


def test_a_light_mentor_never_sees_the_share() -> None:
    assert "share" in scenes(GOODNESS, ACTIVE, FLAGS)
    assert "share" not in scenes(GOODNESS, LIGHT, FLAGS)
    assert "share" not in scenes(replace(GOODNESS, share_pct=None), ACTIVE, FLAGS)


def test_reviews_show_with_one_written_review() -> None:
    assert "reviews" in scenes(GOODNESS, ACTIVE, FLAGS)
    assert "reviews" not in scenes(MUHAMMAD, ACTIVE, FLAGS)


def test_topics_need_a_mapped_topic() -> None:
    assert "topics" in scenes(GOODNESS, ACTIVE, FLAGS)
    assert "topics" not in scenes(replace(GOODNESS, top_topic=None), ACTIVE, FLAGS)


def test_no_archetype_skips_the_reveal() -> None:
    assert "archetype" in scenes(GOODNESS, LIGHT, FLAGS)
    assert "archetype" not in scenes(GOODNESS, replace(LIGHT, archetype=None), FLAGS)


def test_goals_off_drops_the_goals_scene() -> None:
    assert "goals" not in scenes(GOODNESS, ACTIVE, effective_flags({"goals": False}))


def test_a_scene_switch_and_a_mentor_override_each_drop_a_scene() -> None:
    switched = effective_flags({"scenes": {"reviews": {"enabled": False}}})

    assert "reviews" not in scenes(GOODNESS, ACTIVE, switched)
    assert "reach" not in scenes(GOODNESS, ACTIVE, FLAGS, hidden=["reach"])
    on = effective_flags({"scenes": {"reviews": {"enabled": True}}})
    assert "reviews" in scenes(GOODNESS, ACTIVE, on)


def test_the_carousel_follows_the_letter_with_share_before_topics() -> None:
    assert carousel_pages(scenes(GOODNESS, ACTIVE, FLAGS), GOODNESS) == [
        "letter", "minutes", "reach", "consistency", "rhythm", "share", "rating", "archetype", "ps",
    ]  # fmt: skip
    assert carousel_pages(scenes(MUHAMMAD, LIGHT, FLAGS), MUHAMMAD) == [
        "letter", "minutes", "reach", "momentum", "rhythm", "topics", "archetype", "ps",
    ]  # fmt: skip


def test_the_rating_page_needs_a_rating_as_well_as_a_written_review() -> None:
    unrated = replace(GOODNESS, rating=None)

    assert "rating" not in carousel_pages(scenes(unrated, ACTIVE, FLAGS), unrated)


def test_a_retired_key_switched_off_or_hidden_still_hides_its_successor() -> None:
    """What the team turned off before the keys changed stays off."""
    switched = effective_flags({"scenes": {"rating": {"enabled": False}}})

    assert "reviews" not in scenes(GOODNESS, ACTIVE, switched)
    assert "reviews" not in scenes(GOODNESS, ACTIVE, FLAGS, hidden=["rating"])
    assert "reviews" in scenes(GOODNESS, ACTIVE, FLAGS)


def test_momentum_switched_off_hides_only_the_light_line_not_the_bars() -> None:
    """``momentum`` is a scene again, no longer a retired name for ``consistency``."""
    switched = effective_flags({"scenes": {"momentum": {"enabled": False}}})

    assert "momentum" not in scenes(GOODNESS, LIGHT, switched)
    assert "consistency" in scenes(GOODNESS, ACTIVE, switched)


def _week(*weekdays: int) -> LetterFigures:
    return replace(GOODNESS, sessions=sum(weekdays), weekdays=list(weekdays))


@pytest.mark.parametrize(
    "weekdays",
    [
        (1, 0, 0, 0, 0, 1, 1),  # three sessions, three days tied
        (0, 0, 0, 1, 0, 0, 0),  # one session
        (2, 2, 0, 0, 0, 0, 0),  # two days tied
    ],
)
def test_every_mentor_with_a_session_plays_the_rhythm_scene(weekdays: tuple[int, ...]) -> None:
    """Owner, 17 Dec: the day page has no minimum."""
    figures = _week(*weekdays)

    assert "rhythm" in scenes(figures, ACTIVE, FLAGS)


def test_a_year_without_sessions_has_no_rhythm_scene() -> None:
    assert "rhythm" not in scenes(_week(0, 0, 0, 0, 0, 0, 0), ACTIVE, FLAGS)


def test_three_sessions_with_one_day_ahead_play_the_rhythm_scene() -> None:
    figures = _week(2, 0, 0, 0, 0, 1, 0)

    assert "rhythm" in scenes(figures, ACTIVE, FLAGS)
    assert "rhythm" in carousel_pages(scenes(figures, ACTIVE, FLAGS), figures)
