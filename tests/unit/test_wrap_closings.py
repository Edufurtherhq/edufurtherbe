"""The letter's closing sentences and its word limit (decision 379, owner 13 Dec)."""

from dataclasses import replace
from decimal import Decimal
from typing import Any

import pytest
from tests.unit.helpers.wrap_content import LETTER, MENTOR, a_file, refused
from tests.unit.helpers.wrap_scenes import ACTIVE, GOODNESS, LIGHT, MUHAMMAD, REVIEW

from app.domain.wrap_badges import WORDSMITH_ARCHETYPE, activity_badge, day_badge, joining_badge
from app.domain.wrap_closings import BODY_MAX_WORDS, RETURNING_FROM, Closing, earned, fitted
from app.domain.wrap_content import letter_content, over_limit, parse_file
from app.domain.wrap_figures import Rating, rating

CLOSINGS = {
    "founding": "That makes {first_name} one of our founding mentors.",
    "day_monday": "Many of those minutes opened {first_name}'s week.",
    "day_midweek": "Much of it came midweek.",
    "day_friday": "Much of it came on a Friday.",
    "day_weekend": "Much of it came at the weekend.",
    "day_tied": "{first_name} showed up on {tied_days}.",
    "day_one": "{first_name} gave a {day_name} to someone else's future.",
    "returning": "{returning} of them came back for more.",
    "put_into_words": "{first_name} helped them put into words who they are.",
    "momentum": "{first_name} saved the strongest months for last.",
    "five_star_quote": "The one review gave five stars: “{review_text}”",
    "five_star_all": "Every review {first_name} has received gave five stars.",
    "five_star_one": "The one review {first_name} has received gave five stars.",
    "mentee_quote": "One mentee wrote: “{review_text}”",
    "share": "One in every {one_in} minutes this year was {first_name}'s.",
    "anchor": "Our community leans on {first_name}.",
    "recommend_named": "We call {first_name} {archetype_name}, and we recommend {first_name}.",
    "recommend": "We recommend {first_name} without reservation.",
}


def keys(found: list[Closing]) -> list[str]:
    return [closing.key for closing in found]


def with_closings(**entry: Any) -> dict[str, Any]:
    raw = a_file()
    raw["defaults"]["closings"] = CLOSINGS
    raw["mentors"][0].update(entry)
    return parse_file(raw, edition="mentor_2026").mentors[MENTOR]


def test_a_busy_anchor_with_every_rating_five_earns_its_closings_in_reading_order() -> None:
    found = earned(GOODNESS, ACTIVE)

    assert keys(found) == [
        "returning",
        "put_into_words",
        "five_star_all",
        "share",
        "anchor",
        "recommend_named",
    ]
    assert found[3].values == {"one_in": "three"}  # 100 / 33.6 = 2.98
    assert found[5].values == {"archetype_name": "the Anchor"}


def test_a_light_year_with_no_review_and_no_archetype_still_gets_the_plain_recommendation() -> None:
    assert keys(earned(MUHAMMAD, replace(LIGHT, archetype=None))) == ["recommend"]


def test_a_founding_mentor_and_momentum_come_from_their_stamps() -> None:
    doc = replace(
        LIGHT,
        archetype=WORDSMITH_ARCHETYPE,
        stamps=[joining_badge(2024, 2026), activity_badge([0] * 7 + [1, 1, 1, 1, 2])],
    )
    found = earned(replace(MUHAMMAD, busiest_month=12), doc)

    assert keys(found) == ["founding", "momentum", "recommend_named"]
    assert keys(earned(MUHAMMAD, replace(doc, stamps=[joining_badge(2025, 2026)])))[0] != (
        "founding"
    )


@pytest.mark.parametrize(
    ("rating", "reviews", "expected"),
    [
        (Rating(5.0, 1, all_top=True), [REVIEW], "five_star_quote"),
        (Rating(5.0, 1, all_top=True), [replace(REVIEW, text="x" * 161)], "five_star_one"),
        (Rating(5.0, 1, all_top=True), [], "five_star_one"),
        (Rating(5.0, 3, all_top=True), [REVIEW], "five_star_all"),
        # 19 fives and a 4 is 4.95, shown as 5.0: not every review gave five stars.
        (Rating(5.0, 20, all_top=False), [REVIEW], "mentee_quote"),
        # Never from the written reviews alone: a 4.8 aggregate claims no five stars.
        (Rating(4.8, 3), [REVIEW], "mentee_quote"),
        (None, [REVIEW], "mentee_quote"),
        (None, [replace(REVIEW, text="x" * 161)], None),
    ],
)
def test_the_review_sentence_follows_the_aggregate(
    rating: Rating | None, reviews: list[Any], expected: str | None
) -> None:
    figures = replace(MUHAMMAD, rating=rating, reviews=reviews)
    found = [k for k in keys(earned(figures, LIGHT)) if "five_star" in k or k == "mentee_quote"]

    assert found == ([] if expected is None else [expected])


@pytest.mark.parametrize(
    ("share", "one_in"), [(None, None), (80.0, None), (50.0, "two"), (9.0, "11")]
)
def test_the_share_sentence_needs_one_in_two_or_more(
    share: float | None, one_in: str | None
) -> None:
    found = {c.key: c.values for c in earned(replace(GOODNESS, share_pct=share), ACTIVE)}

    assert found.get("share") == (None if one_in is None else {"one_in": one_in})


def day_keys(found: list[Closing]) -> list[Closing]:
    return [closing for closing in found if closing.key.startswith("day_")]


@pytest.mark.parametrize(
    ("day", "key"),
    [
        (1, "day_monday"),
        (2, "day_midweek"),
        (4, "day_midweek"),
        (5, "day_friday"),
        (7, "day_weekend"),
    ],
)
def test_one_day_clearly_ahead_says_the_stamp_s_sentence(day: int, key: str) -> None:
    week = [1] * 7
    week[day - 1] = 9
    figures = replace(GOODNESS, weekdays=week, favourite_day=day)
    doc = replace(ACTIVE, stamps=[day_badge(day)])

    assert keys(day_keys(earned(figures, doc))) == [key]


@pytest.mark.parametrize(
    ("weekdays", "favourite", "said"),
    [
        # Goodness: Wednesdays and Saturdays level, the most recent a Saturday.
        ([0, 0, 5, 0, 0, 5, 0], 6, "Saturdays and Wednesdays"),
        ([0, 0, 2, 0, 2, 0, 2], 3, "Wednesdays, Fridays and Sundays"),
        # One session on each: never "Sundays" for a single Sunday.
        ([0, 0, 1, 0, 0, 0, 1], 7, "a Sunday and a Wednesday"),
    ],
)
def test_tied_days_are_all_named_the_stamp_s_first(
    weekdays: list[int], favourite: int, said: str
) -> None:
    """Owner, 17 Dec: "much of it came" on one tied day would not be true."""
    figures = replace(GOODNESS, sessions=sum(weekdays), weekdays=weekdays, favourite_day=favourite)
    doc = replace(ACTIVE, stamps=[day_badge(favourite)])

    assert day_keys(earned(figures, doc)) == [Closing("day_tied", {"tied_days": said})]


@pytest.mark.parametrize(
    ("weekdays", "favourite", "key"),
    [
        ([0, 0, 0, 0, 0, 9, 9], 7, "day_weekend"),  # Saturday and Sunday: both weekend
        ([0, 2, 0, 2, 0, 0, 0], 4, "day_midweek"),  # Tuesday and Thursday: both midweek
    ],
)
def test_a_tie_inside_one_part_of_the_week_keeps_the_stamp_s_sentence(
    weekdays: list[int], favourite: int, key: str
) -> None:
    figures = replace(GOODNESS, sessions=sum(weekdays), weekdays=weekdays, favourite_day=favourite)
    doc = replace(ACTIVE, stamps=[day_badge(favourite)])

    assert day_keys(earned(figures, doc)) == [Closing(key)]


@pytest.mark.parametrize(("sessions", "first"), [(2, True), (3, False)])
def test_a_day_sentence_under_three_sessions_goes_first(sessions: int, first: bool) -> None:
    """Two Fridays had no sentence before 17 Dec, so theirs never pushes out
    an approved one; from three sessions it keeps its usual place."""
    week = [0, 0, 0, 0, sessions, 0, 0]
    figures = replace(GOODNESS, sessions=sessions, weekdays=week, favourite_day=5)
    doc = replace(ACTIVE, stamps=[day_badge(5)])

    [line] = day_keys(earned(figures, doc))
    assert line.key == "day_friday"
    assert (line.drop == 0) is first


def test_a_single_session_names_its_day_and_not_the_count() -> None:
    figures = replace(GOODNESS, sessions=1, weekdays=[0, 0, 0, 0, 0, 0, 1], favourite_day=7)
    doc = replace(ACTIVE, stamps=[day_badge(7)])

    assert day_keys(earned(figures, doc)) == [Closing("day_one", {"day_name": "Sunday"})]


def test_a_year_without_sessions_has_no_day_sentence() -> None:
    figures = replace(GOODNESS, sessions=0, weekdays=[0] * 7)

    assert day_keys(earned(figures, ACTIVE)) == []


def test_the_new_day_sentences_drop_first_so_approved_words_stay() -> None:
    """A tie or one-session sentence never pushes out a sentence the owner
    already approved (Ujunwa's letter sits at 137 of 140 words)."""
    paragraphs = ["word " * 130]
    tied = (
        Closing("day_tied", {"tied_days": "Fridays and Thursdays"}),
        "Ujunwa showed up on Fridays and Thursdays.",
    )
    words_line = (Closing("put_into_words"), "Ujunwa helped them put it into words.")

    body = fitted(paragraphs, [tied, words_line], BODY_MAX_WORDS)

    assert "put it into words" in " ".join(body)
    assert "showed up" not in " ".join(body)


@pytest.mark.parametrize(
    ("returning", "shown"), [(RETURNING_FROM - 1, False), (RETURNING_FROM, True)]
)
def test_the_returning_sentence_needs_three_who_came_back(returning: int, shown: bool) -> None:
    found = keys(earned(replace(GOODNESS, returning=returning), ACTIVE))

    assert ("returning" in found) is shown


def test_share_and_anchor_are_an_active_mentor_s_pair() -> None:
    assert {"share", "anchor"} <= set(keys(earned(GOODNESS, replace(ACTIVE, archetype=None))))
    light = keys(earned(GOODNESS, LIGHT))
    assert "share" not in light
    assert "anchor" not in light
    assert "anchor" not in keys(earned(replace(GOODNESS, share_pct=None), ACTIVE))


def test_the_day_and_returning_sentences_extend_the_pm_s_third_paragraph() -> None:
    doc = replace(ACTIVE, stamps=[day_badge(2)])
    entry = with_closings()
    entry.pop("personal_line")
    letter = letter_content(entry, replace(LETTER, doc=doc), [])["letter"]

    assert letter[2] == (
        "Goodness gave 21 students 2,160 minutes. "
        "Much of it came midweek. 6 of them came back for more."
    )


def test_extensions_land_on_the_pm_s_paragraph_not_the_personal_line() -> None:
    letter = letter_content(with_closings(), LETTER, [])["letter"]

    assert letter[2] == "Your notes became the draft three mentees took."
    assert letter[3].endswith("6 of them came back for more.")


def test_the_letter_appends_the_given_closings_as_the_design_s_paragraphs() -> None:
    content = letter_content(with_closings(), LETTER, [])

    assert content["body_max_words"] == BODY_MAX_WORDS == 140
    assert content["letter"][4:] == [
        "Goodness helped them put into words who they are. "
        "Every review Goodness has received gave five stars.",
        "One in every three minutes this year was Goodness's. Our community leans on Goodness.",
        "We call Goodness the Anchor, and we recommend Goodness.",
    ]


def test_a_closing_the_file_gives_no_words_for_is_not_shown() -> None:
    raw = a_file()
    raw["defaults"]["closings"] = {"recommend_named": CLOSINGS["recommend_named"]}
    entry = parse_file(raw, edition="mentor_2026").mentors[MENTOR]

    assert letter_content(entry, LETTER, [])["letter"][4:] == [
        "We call Goodness the Anchor, and we recommend Goodness."
    ]


def test_the_founding_sentence_extends_paragraph_two() -> None:
    doc = replace(ACTIVE, stamps=[joining_badge(2024, 2026)])
    letter = letter_content(with_closings(), replace(LETTER, doc=doc), [])["letter"]

    assert letter[1].endswith("That makes Goodness one of our founding mentors.")


def test_closings_drop_lowest_first_to_keep_the_body_within_the_limit() -> None:
    sentences = [
        (Closing("put_into_words"), "a b c"),  # drop 1
        (Closing("anchor"), "d e"),  # drop 2
        (Closing("mentee_quote"), "f g"),  # drop 2, earlier
        (Closing("recommend"), "h i j"),  # drop 6
    ]

    # 15 words is over 10: put_into_words (drop 1) goes, then the later of the drop-2 pair.
    assert fitted(["one two three four five"], sentences, 10) == [
        "one two three four five",
        "d e",
        "h i j",
    ]
    assert fitted(["one two three four five"], sentences, 100)[1:] == ["a b c f g", "d e", "h i j"]


def test_every_served_letter_stays_within_the_limit() -> None:
    long_line = " ".join(["word"] * 100)  # 122 with the paragraphs; every closing won't fit
    content = letter_content(with_closings(personal_line=long_line), LETTER, [])

    assert sum(len(p.split()) for p in content["letter"]) <= BODY_MAX_WORDS
    assert content["letter"][-1].startswith("We call Goodness")


def test_paragraphs_over_the_limit_by_themselves_are_named() -> None:
    entry = with_closings(personal_line=" ".join(["word"] * 150))

    assert over_limit(entry, LETTER) == 150 + 22  # the three paragraphs are 22 words
    assert over_limit(with_closings(), LETTER) is None


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        (lambda f: f["defaults"].update(closings={"farewell": "Bye."}), "unknown key 'farewell'"),
        (
            lambda f: f["defaults"].update(ps="P.S. {review_text}"),
            "{review_text} is only for closings",
        ),
        (lambda f: f["defaults"].update(closings={"recommend": " "}), "must be non-empty text"),
    ],
)
def test_a_bad_closing_is_refused(change: Any, problem: str) -> None:
    raw = a_file()
    change(raw)

    assert any(problem in found for found in refused(raw))


def test_all_top_is_the_unrounded_mean_being_five() -> None:
    assert rating(20, Decimal("4.95")) == Rating(5.0, 20, all_top=False)
    assert rating(3, Decimal("5.0000")) == Rating(5.0, 3, all_top=True)


def test_a_quoted_review_reads_as_one_line() -> None:
    review = replace(REVIEW, text="Motivation.\nHow to search.\n\n  Guidance.")
    figures = replace(MUHAMMAD, rating=None, reviews=[review])

    found = [c for c in earned(figures, LIGHT) if c.key == "mentee_quote"]
    assert found[0].values == {"review_text": "Motivation. How to search. Guidance."}


@pytest.mark.parametrize(("busiest", "says_it"), [(2, False), (7, False), (8, True), (12, True)])
def test_momentum_needs_the_year_s_peak_in_its_last_months(busiest: int, says_it: bool) -> None:
    # Owner, 15 Dec: "saved the strongest months for last" only when true. A
    # Momentum Maker whose busiest month was February does not get it.
    doc = replace(LIGHT, stamps=[activity_badge([3, 9, 0, 0, 0, 0, 0, 4, 4, 4, 4, 4])])
    found = earned(replace(MUHAMMAD, busiest_month=busiest), doc)

    assert ("momentum" in keys(found)) is says_it
