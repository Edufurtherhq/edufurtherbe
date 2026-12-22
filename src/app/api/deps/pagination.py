"""Query parameters more than one endpoint takes: one declaration each.

The paged lists' `limit` and `cursor` live here, and so does any other query
parameter a second endpoint comes to share: it is named through an alias
rather than a second `Query(...)`, so the bound and the wording a client reads
are the same everywhere (`tests/unit/test_query_aliases.py` holds every
dependency to it). A parameter one endpoint alone takes stays where it is used.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Query

from app.api.schemas.common import MAX_PAGE_SIZE, QUEUE_DEFAULT_SIZE, QUEUE_PAGE_SIZE

#: A cursor-paged list's page size, clamped by `clamp_limit`.
PageLimit = Annotated[int | None, Query(ge=1, le=MAX_PAGE_SIZE)]
#: An admin queue's page size, bounded by `queue_limit`.
QueueLimit = Annotated[int | None, Query(ge=1, le=QUEUE_PAGE_SIZE)]

#: The opaque cursor a previous page answered, in each of the wordings the
#: lists publish (kept apart, so no published description changes).
PageCursor = Annotated[str | None, Query()]
NextCursor = Annotated[str | None, Query(description="From a previous `next_cursor`.")]
PreviousPageCursor = Annotated[
    str | None, Query(description="`next_cursor` from the previous page.")
]


def queue_limit(limit: int | None) -> int:
    """An admin queue's page size: the default when none was asked for."""
    return min(limit or QUEUE_DEFAULT_SIZE, QUEUE_PAGE_SIZE)
