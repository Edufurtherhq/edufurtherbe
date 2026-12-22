"""The PM's content file, checked and filled in (decision 379)."""

import copy
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import yaml
from tests.unit.test_wrap_scenes import ACTIVE, GOODNESS, LIGHT, MUHAMMAD

from app.domain.wrap_content import (
    ContentError,
    FillError,
    LetterValues,
    letter_content,
    parse_file,
    ps_line,
)
from app.domain.wrap_figures import GoalValues

MENTOR = uuid4()
EXAMPLE = Path(__file__).parents[2] / "content" / "wraps" / "example.yaml"
QUOTES = [str(uuid4()) for _ in range(4)]


def a_file() -> dict[str, Any]:
    """The PRD's example file, Goodness's entry."""
    return {
        "edition": "mentor_2026",
        "content_version": 1,
        "defaults": {
            "comparison": {
                "closing": "Time you could have spent in {comparison_count} {comparison_unit} "
                "of your own.",
            },
            "goals_step": {"mentees": 1, "hours": 5, "sessions": 1},
            "letter": [
                "To whom it may concern,",
                "It is my privilege to recommend {first_name}, here since "
                "{member_since_month_year}.",
                "{first_name} gave {mentees} students {minutes} minutes.",
            ],
            "ps": "P.S. In 2027 {first_name} plans {goals.sessions} sessions.",
            "carousel_post": "EduFurther wrote me a letter. {profile_link}",
            "banner_body": "EduFurther wrote you a letter of recommendation.",
        },
        "mentors": [
            {
                "mentor_id": str(MENTOR),
                "quote_review_ids": QUOTES[:3],
                "carousel_quote_review_id": QUOTES[0],
                "personal_line": "Your notes became the draft three mentees took.",
            }
        ],
        "platform": {"wins": 8, "wins_line": "Eight futures.", "quote_review_ids": [QUOTES[3]]},
    }


def refused(raw: Any) -> list[str]:
    with pytest.raises(ContentError) as caught:
        parse_file(raw, edition="mentor_2026")
    return caught.value.problems


LETTER = LetterValues(
    first_name="Goodness",
    figures=GOODNESS,
    member_since=(2024, 9),
    profile_link="https://app.example.test/mentors/goodness",
    doc=ACTIVE,
)


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------


def test_a_good_file_merges_each_entry_over_the_defaults() -> None:
    parsed = parse_file(a_file(), edition="mentor_2026")

    entry = parsed.mentors[MENTOR]
    assert parsed.content_version == "1"
    assert "archetype" not in entry and "stamps" not in entry
    assert entry["letter"][0] == "To whom it may concern,"
    assert "mentor_id" not in entry
    assert parsed.review_ids(MENTOR) == [UUID(q) for q in QUOTES[:3]]
    assert parsed.platform_review_ids() == [UUID(QUOTES[3])]
    assert parsed.edition["platform"]["wins"] == 8


def test_an_entry_overrides_a_number_object_field_by_field() -> None:
    raw = a_file()
    raw["defaults"]["quiz_minutes"] = {"min": 0, "max": 2880, "step": 30}
    raw["mentors"][0]["quiz_minutes"] = {"step": 10}

    quiz = parse_file(raw, edition="mentor_2026").mentors[MENTOR]["quiz_minutes"]

    assert quiz == {"min": 0, "max": 2880, "step": 10}


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        (lambda f: f.update(colour="blue"), "unknown key 'colour'"),
        (lambda f: f["mentors"][0].update(nickname="G"), "unknown key 'nickname'"),
        (lambda f: f["defaults"].update(mentor_id="x"), "unknown key 'mentor_id'"),
        (lambda f: f.update(edition="mentor_2025"), "must be 'mentor_2026'"),
        (
            lambda f: f["mentors"][0].pop("personal_line") and f["defaults"].pop("letter"),
            "missing 'letter'",
        ),
        (lambda f: f["defaults"].pop("ps"), "missing 'ps'"),
        (lambda f: f["defaults"].pop("comparison"), "missing comparison.closing"),
        # The server computes both since 12 Dec: a file naming either is refused.
        (lambda f: f["mentors"][0].update(archetype={"name": "A"}), "unknown key 'archetype'"),
        (lambda f: f["defaults"].update(stamps=[]), "unknown key 'stamps'"),
        (
            lambda f: f["mentors"][0].update(quote_review_ids=[*QUOTES, str(uuid4())]),
            "at most 4 quotes",
        ),
        (lambda f: f["defaults"]["letter"].append("{mentee_name} says hi"), "{mentee_name}"),
        (lambda f: f["defaults"].update(banner_body="Set {goals.hours}"), "only for ps"),
        (lambda f: f["defaults"].update(banner_body="Odd } brace"), "without its pair"),
        (lambda f: f["defaults"].update(banner_body="{first_name.__class__}"), "unknown"),
        (lambda f: f["mentors"][0].update(mentor_id="nope"), "not an id"),
        (lambda f: f["mentors"].append(copy.deepcopy(f["mentors"][0])), "appears twice"),
        (lambda f: f["mentors"][0].update(quiz_minutes={"max": -1}), "whole number"),
        (
            lambda f: f["mentors"][0].update(comparison={"unit_minutes": 60}),
            "unit_label and unit_minutes go together",
        ),
        (lambda f: f["platform"].update(stars=5), "unknown key 'stars'"),
        (lambda f: f["mentors"][0].update(quote_review_ids=["not-an-id"]), "not an id"),
        (lambda f: f["mentors"][0].update(quote_review_ids="abc"), "must be a list"),
        (lambda f: f["mentors"][0].update(quote_review_ids=None), "must be a list"),
        (lambda f: f["mentors"][0].update(carousel_quote_review_id=12), "not an id"),
        (
            lambda f: f["mentors"][0].update(
                quote_review_ids=[QUOTES[0], QUOTES[0].upper(), QUOTES[1]]
            ),
            "named twice",
        ),
        (lambda f: f["platform"].update(quote_review_ids=5), "must be a list"),
        (lambda f: f["platform"].update(wins="eight"), "whole number"),
        (lambda f: f["platform"].update(shipped=[{"icon": "x"}]), "{icon, name}"),
        (lambda f: f["platform"].update(shipped=[{"icon": "x", "name": "y"}] * 11), "at most 10"),
        (lambda f: f["platform"].update(quote_review_ids=QUOTES[:4]), "at most 3 quotes"),
        (
            lambda f: f["mentors"][0].update(quote_review_ids=[*QUOTES, "not-an-id"]),
            "at most 4 quotes",
        ),
        (lambda f: f["platform"].update(quote_review_ids=[QUOTES[0], 7]), "not an id"),
        (lambda f: f["platform"].update(quote_review_ids=[QUOTES[0]] * 2), "named twice"),
        (lambda f: f["platform"].update(shipped_period=""), "platform.shipped_period"),
        (lambda f: f["platform"].update(journeys_line=7), "platform.journeys_line"),
        (lambda f: f["platform"].update(wins_line="Hi {first_name}"), "takes no { or }"),
        (lambda f: f["defaults"].update(goals_step={"hours": 0}), "must be 1 to"),
        (lambda f: f["defaults"].update(goals_start={"mentees": 500}), "must be 1 to 200"),
        (
            lambda f: f["mentors"][0].update(carousel_quote_review_id=QUOTES[3]),
            "must be one of quote_review_ids",
        ),
        (
            lambda f: f["mentors"][0].update(quote_review_ids=[QUOTES[0], QUOTES[0]]),
            "named twice",
        ),
    ],
)
def test_the_whole_file_is_refused_naming_the_problem(change: Any, problem: str) -> None:
    raw = a_file()
    change(raw)

    assert any(problem in found for found in refused(raw)), refused(raw)


def test_every_problem_is_named_at_once() -> None:
    raw = a_file()
    raw["defaults"].pop("ps")
    raw["defaults"]["banner_body"] = "{nope}"

    assert len(refused(raw)) == 2


# --------------------------------------------------------------------------
# Filling in
# --------------------------------------------------------------------------


def content(raw: dict[str, Any] | None = None, letter: LetterValues = LETTER) -> dict[str, Any]:
    stored = parse_file(raw or a_file(), edition="mentor_2026").mentors[MENTOR]
    return letter_content(stored, letter, [])


def test_every_placeholder_is_filled_and_the_personal_line_is_third() -> None:
    filled = content()

    assert filled["letter"] == [
        "To whom it may concern,",
        "It is my privilege to recommend Goodness, here since September 2024.",
        "Your notes became the draft three mentees took.",
        "Goodness gave 21 students 2,160 minutes.",
    ]
    assert "archetype" not in filled and "stamps" not in filled
    assert filled["carousel_post"].endswith("https://app.example.test/mentors/goodness")


def test_what_the_file_leaves_out_is_worked_out_from_the_figures() -> None:
    filled = content()

    assert filled["comparison"] == {
        "unit_label": "university lectures",
        "unit_minutes": 90,
        "count": 24,
        "closing": "Time you could have spent in 24 university lectures of your own.",
    }
    assert filled["quiz_minutes"] == {
        "min": 0, "max": 3300, "step": 50, "start": 1650, "tolerance": 216,
    }  # fmt: skip
    assert filled["goals"]["start"] == {"mentees": 26, "hours": 44, "sessions": 44}
    assert filled["goals"]["limits"]["hours"] == [5, 500]


def test_the_comparison_unit_follows_the_tier_not_the_minutes() -> None:
    """Owner, 15 Dec: a light mentor's minutes are 50-minute class periods
    however many there are, an active mentor's 90-minute lectures however few."""
    light = content(letter=replace(LETTER, figures=replace(MUHAMMAD, minutes=2000), doc=LIGHT))
    few = content(letter=replace(LETTER, figures=replace(MUHAMMAD, minutes=150)))

    assert light["comparison"]["unit_label"] == "class periods"
    assert (light["comparison"]["unit_minutes"], light["comparison"]["count"]) == (50, 40)
    assert few["comparison"]["unit_label"] == "university lectures"
    assert (few["comparison"]["unit_minutes"], few["comparison"]["count"]) == (90, 2)


@pytest.mark.parametrize(
    ("minutes", "doc", "label"),
    [
        (50, "light", "class period"),
        (60, "light", "class period"),
        (90, "active", "university lecture"),
    ],
)
def test_one_unit_reads_in_the_singular_in_the_label_and_the_closing(
    minutes: int, doc: str, label: str
) -> None:
    """Frontend, 15 Dec: "1 class period", never "1 class periods"."""
    tier = LIGHT if doc == "light" else ACTIVE
    filled = content(letter=replace(LETTER, figures=replace(MUHAMMAD, minutes=minutes), doc=tier))

    assert (filled["comparison"]["count"], filled["comparison"]["unit_label"]) == (1, label)
    assert filled["comparison"]["closing"] == f"Time you could have spent in 1 {label} of your own."


def test_a_label_the_file_names_is_used_as_written_at_one() -> None:
    raw = a_file()
    raw["mentors"][0]["comparison"] = {"unit_label": "films", "unit_minutes": 2000}

    filled = content(raw)  # 2,160 minutes in 2,000-minute films: one

    assert (filled["comparison"]["count"], filled["comparison"]["unit_label"]) == (1, "films")


def test_a_value_in_the_file_wins_over_the_worked_out_one() -> None:
    raw = a_file()
    raw["mentors"][0]["quiz_minutes"] = {"max": 2880, "start": 1200, "step": 30}
    raw["mentors"][0]["goals_start"] = {"hours": 40, "mentees": None}
    raw["mentors"][0]["comparison"] = {"unit_label": "films", "unit_minutes": 120}

    filled = content(raw)

    assert filled["quiz_minutes"]["max"] == 2880 and filled["quiz_minutes"]["start"] == 1200
    assert filled["goals"]["start"] == {"mentees": 26, "hours": 40, "sessions": 44}
    assert filled["comparison"]["unit_label"] == "films"
    assert filled["comparison"]["count"] == 18


def test_a_quiz_out_of_order_is_refused() -> None:
    raw = a_file()
    raw["mentors"][0]["quiz_minutes"] = {"start": 9000}

    with pytest.raises(FillError, match="min <= start <= max"):
        content(raw)


def test_words_naming_a_hidden_figure_cannot_fill() -> None:
    raw = a_file()
    raw["mentors"][0]["personal_line"] = "You gave {share_pct}% of all mentoring time."

    assert "33.6%" in content(raw)["letter"][2]
    with pytest.raises(FillError, match="share_pct"):
        content(raw, replace(LETTER, figures=MUHAMMAD))


def test_the_ps_fills_once_goals_exist() -> None:
    stored = parse_file(a_file(), edition="mentor_2026").mentors[MENTOR]

    line = ps_line(stored, LETTER, GoalValues(mentees=30, hours=50, sessions=1200))

    assert line == "P.S. In 2027 Goodness plans 1,200 sessions."


def test_filled_text_is_not_filled_again() -> None:
    sneaky = replace(LETTER, first_name="{minutes}")

    assert content(letter=sneaky)["letter"][1].startswith(
        "It is my privilege to recommend {minutes}"
    )


def test_four_quotes_is_the_limit_and_the_carousel_s_is_one_of_them() -> None:
    raw = a_file()
    raw["mentors"][0]["quote_review_ids"] = QUOTES
    raw["mentors"][0]["carousel_quote_review_id"] = QUOTES[2]

    parsed = parse_file(raw, edition="mentor_2026")

    assert len(parsed.review_ids(MENTOR)) == 4
    served = [
        {"review_id": q, "text": "t", "first_name": "A", "recommend_score": 9} for q in QUOTES
    ]
    filled = letter_content(parsed.mentors[MENTOR], LETTER, served)
    assert filled["carousel_quote_review_id"] == QUOTES[2]
    # Taken down since, or every quote switched off: the page has none.
    assert (
        letter_content(parsed.mentors[MENTOR], LETTER, served[:2])["carousel_quote_review_id"]
        is None
    )


def test_no_carousel_quote_is_null() -> None:
    raw = a_file()
    raw["mentors"][0].pop("carousel_quote_review_id")

    assert content(raw)["carousel_quote_review_id"] is None


def test_the_example_file_for_the_pm_parses() -> None:
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))

    parsed = parse_file(raw, edition="mentor_2026")

    entry = parsed.mentors[UUID(int=0)]
    letter = letter_content(entry, LETTER, [])
    assert letter["letter"][1].startswith("It is our privilege to recommend Goodness")
    assert letter["letter"][2].startswith("This year, 21 students working on")


def test_the_platform_words_keep_the_period_and_journeys_line() -> None:
    raw = a_file()
    raw["platform"].update(
        shipped_period="Aug - Nov 2026",
        journeys_line="From Lagos to Leeds.",
        shipped=[{"icon": "x", "name": "y"}] * 10,
        quote_review_ids=QUOTES[:3],
    )

    words = parse_file(raw, edition="mentor_2026").edition["platform"]

    assert words["shipped_period"] == "Aug - Nov 2026"
    assert words["journeys_line"] == "From Lagos to Leeds."
    assert len(words["shipped"]) == 10
    assert words["quote_review_ids"] == QUOTES[:3]


def test_an_empty_platform_quote_list_loads() -> None:
    raw = a_file()
    raw["platform"]["quote_review_ids"] = None

    assert parse_file(raw, edition="mentor_2026").platform_review_ids() == []


def test_a_quiz_that_leaves_out_the_real_minutes_is_refused() -> None:
    raw = a_file()
    raw["defaults"]["quiz_minutes"] = {"max": 1000, "start": 500}

    with pytest.raises(FillError, match="real 2160 minutes"):
        content(raw)


@pytest.mark.parametrize("name", ["favourite_day", "favourite_day_pct"])
def test_words_naming_a_favourite_day_need_a_clear_one(name: str) -> None:
    raw = a_file()
    raw["mentors"][0]["personal_line"] = f"Your favourite day: {{{name}}}."
    tied = replace(GOODNESS, sessions=4, weekdays=[0, 0, 0, 0, 0, 2, 2])

    with pytest.raises(FillError, match=name):
        content(raw, replace(LETTER, figures=tied))


def test_a_clear_favourite_day_fills_its_name() -> None:
    raw = a_file()
    raw["mentors"][0]["personal_line"] = "{favourite_day}, {favourite_day_pct}% of sessions."

    assert content(raw)["letter"][2] == "Wednesday, 33% of sessions."


def test_one_session_is_a_clear_favourite_day() -> None:
    raw = a_file()
    raw["mentors"][0]["personal_line"] = "{favourite_day}."
    one = replace(GOODNESS, sessions=1, weekdays=[0, 0, 0, 0, 0, 0, 1], favourite_day=7)

    assert content(raw, replace(LETTER, figures=one))["letter"][2] == "Sunday."


@pytest.mark.parametrize(
    ("closing", "sentence"),
    [
        ("day_monday", "It came on a {day_name}."),
        ("day_one", "Much of it came on {tied_days}."),
        ("share", "{review_text}"),
    ],
)
def test_a_closing_only_name_is_refused_in_any_other_closing(closing: str, sentence: str) -> None:
    """Checked at load: figures stay live, so a name its closing cannot fill
    would only fail once the mentor earns that closing."""
    raw = a_file()
    raw["defaults"]["closings"] = {closing: sentence}

    with pytest.raises(ContentError, match="only for closings"):
        parse_file(raw, edition="mentor_2026")


@pytest.mark.parametrize(("mentees", "noun"), [(1, "student"), (2, "students"), (21, "students")])
def test_the_students_noun_agrees_with_the_mentee_count(mentees: int, noun: str) -> None:
    raw = a_file()
    raw["defaults"]["letter"][2] = "{mentees} {students_noun} came to {first_name}."
    entry = parse_file(raw, edition="mentor_2026").mentors[MENTOR]
    entry.pop("personal_line")
    letter = replace(LETTER, figures=replace(LETTER.figures, mentees=mentees))

    assert letter_content(entry, letter, [])["letter"][2] == f"{mentees} {noun} came to Goodness."


@pytest.mark.parametrize(("sessions", "noun"), [(1, "session"), (2, "sessions"), (41, "sessions")])
def test_the_sessions_noun_agrees_with_the_session_count(sessions: int, noun: str) -> None:
    # Owner, 15 Dec: "1 sessions" reads machine-made; the post uses this.
    raw = a_file()
    raw["defaults"]["carousel_post"] = "{sessions} {sessions_noun} this year."
    entry = parse_file(raw, edition="mentor_2026").mentors[MENTOR]
    letter = replace(LETTER, figures=replace(LETTER.figures, sessions=sessions))

    assert letter_content(entry, letter, [])["carousel_post"] == f"{sessions} {noun} this year."


@pytest.mark.parametrize(
    ("mentees", "sessions", "line"),
    [
        (1, 1, "P.S. 1 student across 1 session."),
        (2, 3, "P.S. 2 students across 3 sessions."),
    ],
)
def test_the_ps_nouns_agree_with_the_goals(mentees: int, sessions: int, line: str) -> None:
    raw = a_file()
    raw["defaults"]["ps"] = (
        "P.S. {goals.mentees} {goals.students_noun} across {goals.sessions} {goals.sessions_noun}."
    )
    stored = parse_file(raw, edition="mentor_2026").mentors[MENTOR]

    assert ps_line(stored, LETTER, GoalValues(mentees=mentees, hours=5, sessions=sessions)) == line


def test_the_goal_nouns_belong_to_the_ps_alone() -> None:
    raw = a_file()
    raw["defaults"]["banner_body"] = "{goals.students_noun}"

    assert "goals" in " ".join(refused(raw))


def test_an_editions_window_is_its_two_columns() -> None:
    """`WrapEdition.window`: the one place the figures' `[start, end)` is read."""
    import datetime as dt

    from app.domain.mentor_stats import Window
    from app.infra.db.models.wraps import WrapEdition

    start = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    end = dt.datetime(2027, 1, 1, tzinfo=dt.UTC)
    edition = WrapEdition(window_start=start, window_end=end)

    assert edition.window == Window(since=start, until=end)


def test_no_module_rebuilds_an_editions_window() -> None:
    root = Path(__file__).parents[2]
    copies = [
        path.relative_to(root).as_posix()
        for folder in ("src", "scripts")
        for path in (root / folder).rglob("*.py")
        if "edition.window_start, edition.window_end" in path.read_text("utf-8")
    ]
    assert copies == []
