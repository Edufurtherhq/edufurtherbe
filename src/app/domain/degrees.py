"""Degree short forms: how one is recognised, and the level it belongs to.

``B.Sc``, ``BSc`` and ``b.sc`` are one short form, so both the legacy import and
the level a client left out (decision 395) compare `short_form_key`.
"""

from __future__ import annotations

from collections.abc import Hashable, Iterable

from app.domain.institutions import NameIndex, index_names, match

__all__ = ["index_short_forms", "level_named", "short_form_key"]


def short_form_key(raw: str) -> str:
    """``raw`` without its dots, spaces or case: how a short form is looked up."""
    return "".join(character for character in raw if character.isalnum()).casefold()


def index_short_forms[T: Hashable](levels: Iterable[tuple[T, Iterable[str]]]) -> NameIndex[T]:
    """Every level's short forms, for `level_named`. A set, so a level listing
    one form in two spellings is not taken for two levels sharing it."""
    return index_names({(short_form_key(form), level) for level, forms in levels for form in forms})


def level_named[T](abbreviation: str | None, index: NameIndex[T]) -> T | None:
    """The one level offering ``abbreviation``, or ``None``: for no abbreviation,
    one no level offers, and one two levels offer. Never a guess."""
    return None if abbreviation is None else match(short_form_key(abbreviation), index)
