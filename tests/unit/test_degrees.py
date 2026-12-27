"""Which degree level a short form belongs to (`domain.degrees`)."""

from __future__ import annotations

import pytest

from app.domain.degrees import index_short_forms, level_named

LEVELS = index_short_forms(
    [
        ("bachelors", ["B.Sc", "B.A", "B.Ed"]),
        ("masters", ["M.Sc", "M.Ed"]),
        ("doctorate", ["Ph.D", "M.D"]),
    ]
)


@pytest.mark.parametrize("spelling", ["PhD", "Ph.D", "phd", " Ph. D. ", "PHD"])
def test_every_spelling_of_a_short_form_names_its_level(spelling: str) -> None:
    assert level_named(spelling, LEVELS) == "doctorate"


def test_near_neighbours_stay_apart() -> None:
    """`M.Ed` is a master's and `M.D` a doctorate: one letter between them."""
    assert level_named("MEd", LEVELS) == "masters"
    assert level_named("MD", LEVELS) == "doctorate"


@pytest.mark.parametrize("nothing", [None, "", "...", "M.Litt"])
def test_an_abbreviation_no_level_offers_names_none(nothing: str | None) -> None:
    assert level_named(nothing, LEVELS) is None


def test_a_short_form_two_levels_offer_names_neither() -> None:
    levels = index_short_forms([("diploma", ["Cert"]), ("bachelors", ["Cert.", "B.A"])])

    assert level_named("Cert", levels) is None
    assert level_named("BA", levels) == "bachelors"


def test_a_level_listing_one_form_in_two_spellings_keeps_it() -> None:
    assert level_named("bsc", index_short_forms([("bachelors", ["B.Sc", "BSc"])])) == "bachelors"
