"""Degree short forms: how one is recognised, and the level it belongs to.

``B.Sc``, ``BSc`` and ``b.sc`` are one short form, so both the legacy import and
the level a client left out (decision 395) compare `short_form_key`.
"""

from __future__ import annotations

from collections.abc import Hashable, Iterable

__all__ = ["levels_by_short_form", "short_form_key"]


def short_form_key(raw: str) -> str:
    """``raw`` without its dots, spaces or case: how a short form is looked up."""
    return "".join(character for character in raw if character.isalnum()).casefold()


def levels_by_short_form[T: Hashable](levels: Iterable[tuple[T, Iterable[str]]]) -> dict[str, T]:
    """Each short form's key to the one level offering it. A form two levels
    offer names neither: the caller leaves the level empty, never a guess."""
    offered: dict[str, set[T]] = {}
    for level, short_forms in levels:
        for form in short_forms:
            if key := short_form_key(form):
                offered.setdefault(key, set()).add(level)
    return {key: next(iter(found)) for key, found in offered.items() if len(found) == 1}
