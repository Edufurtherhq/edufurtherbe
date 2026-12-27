"""Which degree level a short form belongs to (`domain.degrees`)."""

from __future__ import annotations

import pytest

from app.domain.degrees import levels_by_short_form, short_form_key

LEVELS = [
    ("bachelors", ["B.Sc", "B.A", "B.Ed"]),
    ("masters", ["M.Sc", "M.Ed"]),
    ("doctorate", ["Ph.D", "M.D"]),
]


@pytest.mark.parametrize("spelling", ["PhD", "Ph.D", "phd", " Ph. D. ", "PHD"])
def test_every_spelling_of_a_short_form_is_one_key(spelling: str) -> None:
    assert levels_by_short_form(LEVELS)[short_form_key(spelling)] == "doctorate"


def test_near_neighbours_stay_apart() -> None:
    """`M.Ed` is a master's and `M.D` a doctorate: one letter between them."""
    levels = levels_by_short_form(LEVELS)

    assert levels[short_form_key("MEd")] == "masters"
    assert levels[short_form_key("MD")] == "doctorate"


def test_a_short_form_two_levels_offer_names_neither() -> None:
    levels = levels_by_short_form([("diploma", ["Cert"]), ("bachelors", ["Cert.", "B.A"])])

    assert levels == {"ba": "bachelors"}


def test_a_level_listing_one_form_in_two_spellings_keeps_it() -> None:
    assert levels_by_short_form([("bachelors", ["B.Sc", "BSc"])]) == {"bsc": "bachelors"}


def test_a_form_of_punctuation_alone_names_nothing() -> None:
    assert levels_by_short_form([("bachelors", ["..."])]) == {}
