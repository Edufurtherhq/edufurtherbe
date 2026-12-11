"""The year-end wrap's rules that need no database (decision 379)."""

import datetime as dt

import pytest

from app.domain.enums import WrapStatus
from app.domain.wraps import (
    FLAG_DEFAULTS,
    SLIDE_SECONDS,
    WrapRuleError,
    apply_flag,
    check_move,
    check_window,
    edition_key,
    effective_flags,
    parse_flag,
    scene_key,
)

# --------------------------------------------------------------------------
# Switches
# --------------------------------------------------------------------------


def test_the_launch_defaults_hold_back_only_what_is_not_built() -> None:
    off = {name for name, on in FLAG_DEFAULTS.items() if not on}

    assert off == {"entry_banner", "entry_email", "share_page"}
    assert effective_flags({})["slide_seconds"] == SLIDE_SECONDS.default == 6


@pytest.mark.parametrize(
    ("assignment", "expected"),
    [
        ("quizzes=off", ("quizzes", False)),
        ("quizzes=on", ("quizzes", True)),
        ("Entry_Banner = ON", ("entry_banner", True)),
        ("slide_seconds=8", ("slide_seconds", 8)),
        ("scenes.rating=off", ("scenes.rating", False)),
    ],
)
def test_a_switch_is_parsed(assignment: str, expected: tuple[str, bool | int]) -> None:
    assert parse_flag(assignment) == expected


@pytest.mark.parametrize(
    "assignment",
    [
        "quizes=off",
        "quizzes",
        "quizzes=maybe",
        "quizzes=",
        "slide_seconds=fast",
        f"slide_seconds={SLIDE_SECONDS.low - 1}",
        f"slide_seconds={SLIDE_SECONDS.high + 1}",
        "scenes.=off",
        "scenes.Rating!=off",
        "scenes.rating=7",
    ],
)
def test_an_unknown_switch_or_value_is_refused(assignment: str) -> None:
    with pytest.raises(WrapRuleError):
        parse_flag(assignment)


def test_a_switch_lands_where_effective_flags_reads_it() -> None:
    stored = apply_flag({}, "quizzes", False)
    stored = apply_flag(stored, "slide_seconds", 9)
    stored = apply_flag(stored, "scenes.rating", False)
    stored = apply_flag(stored, "scenes.goals", True)

    flags = effective_flags(stored)

    assert flags["quizzes"] is False
    assert flags["seal"] is True
    assert flags["slide_seconds"] == 9
    assert flags["scenes"] == {"rating": {"enabled": False}, "goals": {"enabled": True}}


def test_applying_a_switch_leaves_the_stored_flags_unchanged() -> None:
    stored = {"scenes": {"rating": {"enabled": True}}}

    apply_flag(stored, "scenes.rating", False)

    assert stored == {"scenes": {"rating": {"enabled": True}}}


def test_a_stored_switch_the_code_no_longer_knows_is_ignored() -> None:
    assert "retired" not in effective_flags({"retired": True})


# --------------------------------------------------------------------------
# Status
# --------------------------------------------------------------------------

ALLOWED = {
    (WrapStatus.DRAFT, WrapStatus.PREVIEW),
    (WrapStatus.PREVIEW, WrapStatus.DRAFT),
    (WrapStatus.PREVIEW, WrapStatus.LIVE),
    (WrapStatus.LIVE, WrapStatus.ARCHIVED),
}


@pytest.mark.parametrize(
    ("current", "target"), [(a, b) for a in WrapStatus for b in WrapStatus if a != b]
)
def test_only_the_planned_status_moves_are_allowed(current: WrapStatus, target: WrapStatus) -> None:
    if (current, target) in ALLOWED:
        check_move(current, target)
    else:
        with pytest.raises(WrapRuleError):
            check_move(current, target)


@pytest.mark.parametrize("status", list(WrapStatus))
def test_staying_put_is_refused(status: WrapStatus) -> None:
    with pytest.raises(WrapRuleError):
        check_move(status, status)


# --------------------------------------------------------------------------
# Keys
# --------------------------------------------------------------------------


@pytest.mark.parametrize("key", ["mentor_2026", "platform_2026", "m27"])
def test_an_edition_key_is_lowercase_letters_digits_and_underscores(key: str) -> None:
    assert edition_key(key) == key


@pytest.mark.parametrize("key", ["", "Mentor_2026", "mentor-2026", "mentor 2026", "mentor/2026"])
def test_any_other_key_is_refused(key: str) -> None:
    with pytest.raises(WrapRuleError):
        edition_key(key)


@pytest.mark.parametrize("key", ["rating", "quiz_1"])
def test_a_scene_key_is_shaped_like_an_edition_key(key: str) -> None:
    assert scene_key(key) == key


@pytest.mark.parametrize("key", ["", "Rating", "rating!"])
def test_any_other_scene_key_is_refused(key: str) -> None:
    with pytest.raises(WrapRuleError):
        scene_key(key)


JAN = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)


def test_a_year_window_is_accepted() -> None:
    check_window(2026, JAN, JAN.replace(year=2027))


@pytest.mark.parametrize(
    ("year", "end"),
    [(2019, JAN.replace(year=2027)), (2101, JAN.replace(year=2027)), (2026, JAN)],
    ids=["year too early", "year too late", "empty window"],
)
def test_an_impossible_year_or_window_is_refused(year: int, end: dt.datetime) -> None:
    with pytest.raises(WrapRuleError):
        check_window(year, JAN, end)
