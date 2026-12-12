"""Which scenes and carousel pages a mentor's letter has (decision 379)."""

from dataclasses import replace

from app.domain.wrap_figures import AllTime, LetterFigures, Rating, TopicShare
from app.domain.wrap_scenes import carousel_pages, scenes
from app.domain.wraps import effective_flags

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
    top_pct=6,
    topics=[TopicShare("document-preparation", "Document preparation", 42)],
    rating=Rating(value=5.0, count=4),
)
#: A light year: four active months, under the share floor, no review.
MUHAMMAD = replace(
    GOODNESS,
    months=[0, 0, 0, 0, 1, 0, 0, 0, 2, 1, 1, 0],
    active_months=4,
    share_pct=None,
    top_pct=None,
    rating=None,
)
FLAGS = effective_flags({})


def test_a_full_year_plays_every_scene_but_momentum() -> None:
    assert scenes(GOODNESS, FLAGS) == [
        "envelope", "member_since", "contents", "minutes", "reach", "consistency",
        "rhythm", "share", "topics", "rating", "archetype", "recap", "goals", "letter",
    ]  # fmt: skip


def test_a_light_year_swaps_in_momentum_and_drops_share_and_rating() -> None:
    shown = scenes(MUHAMMAD, FLAGS)

    assert "momentum" in shown and "consistency" not in shown
    assert "share" not in shown and "rating" not in shown


def test_six_active_months_is_consistency_five_is_momentum() -> None:
    assert "consistency" in scenes(replace(GOODNESS, active_months=6), FLAGS)
    assert "momentum" in scenes(replace(GOODNESS, active_months=5), FLAGS)


def test_no_topic_drops_the_topics_scene() -> None:
    assert "topics" not in scenes(replace(GOODNESS, topics=[]), FLAGS)


def test_goals_off_drops_the_goals_scene() -> None:
    assert "goals" not in scenes(GOODNESS, effective_flags({"goals": False}))


def test_a_scene_switch_and_a_mentor_override_each_drop_a_scene() -> None:
    switched = effective_flags({"scenes": {"rating": {"enabled": False}}})

    assert "rating" not in scenes(GOODNESS, switched)
    assert "reach" not in scenes(GOODNESS, FLAGS, hidden=["reach"])
    assert "rating" in scenes(GOODNESS, effective_flags({"scenes": {"rating": {"enabled": True}}}))


def test_the_carousel_follows_the_letter_with_share_before_topics() -> None:
    assert carousel_pages(scenes(GOODNESS, FLAGS)) == [
        "letter", "minutes", "reach", "consistency", "rhythm", "share", "rating", "archetype", "ps",
    ]  # fmt: skip
    assert carousel_pages(scenes(MUHAMMAD, FLAGS)) == [
        "letter", "minutes", "reach", "momentum", "rhythm", "topics", "archetype", "ps",
    ]  # fmt: skip
