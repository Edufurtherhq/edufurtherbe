"""A repeatable `?name=` filter whose values come from a catalogue."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Annotated

from pydantic import StringConstraints

from app.api.schemas.common import StorableText
from app.core.errors import ValidationError

__all__ = ["MAX_FILTER_VALUES", "CatalogueKeys", "checked_filter"]

#: An input bound on one value. Slugs and codes are all far shorter; this only
#: keeps what a 422 echoes back short.
MAX_KEY_LENGTH = 60
#: And how many values one such filter takes: not any catalogue's size, which
#: would be a second copy of a number that moves.
MAX_FILTER_VALUES = 10

#: Such a filter as a request sends it; each endpoint wraps it in its own
#: `Query`, which holds the description and how many it takes.
#:
#: `StorableText` per item, not on the list: a NUL in a slug reached Postgres
#: and was a 500 from one anonymous request (#97).
CatalogueKeys = (
    list[Annotated[str, StringConstraints(max_length=MAX_KEY_LENGTH), StorableText]] | None
)


async def checked_filter(
    values: Sequence[str] | None, known: Callable[[list[str]], Awaitable[set[str]]], what: str
) -> list[str]:
    """The values to filter by, trimmed, in order, once each.

    A value that empties is no filter, as a blank `q` is no search. One that
    ``known`` does not answer with is **refused rather than matching nothing**:
    a typo would otherwise render as an empty list and read as a supply problem.
    """
    wanted = list(dict.fromkeys(s for s in (v.strip() for v in values or ()) if s))
    unknown = set(wanted) - await known(wanted)
    if unknown:
        raise ValidationError(f"unknown {what}: {', '.join(sorted(unknown))}")
    return wanted
