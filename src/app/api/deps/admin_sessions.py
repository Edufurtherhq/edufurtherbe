"""The admin Sessions page's reads: the counts and the paged list (decision 388),
and one session's drawer (decision 389).

Every live grant may look (`QueueViewerDep`), as on the Mentors page.
"""

from __future__ import annotations

import datetime as dt
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Query
from pydantic import AwareDatetime

from app.api.deps.core import QueueViewerDep, SessionDep
from app.api.schemas.admin_sessions import (
    AdminSessionRead,
    AdminSessionRowRead,
    AdminSessionsSummaryRead,
)
from app.api.schemas.common import (
    MAX_PAGE_SIZE,
    MAX_QUERY_LENGTH,
    Page,
    StorableText,
    clamp_limit,
    decode_cursor,
    encode_cursor,
)
from app.core.errors import NO_SUCH_SESSION, NotFoundError, ValidationError
from app.domain.admin_sessions import AdminSessionSearch, AdminSessionSort
from app.domain.enums import SessionStatus
from app.infra.db.admin_sessions import session_detail, session_rows, sessions_summary
from app.infra.db.session_answers_store import session_answers

_Q = Annotated[
    str | None,
    Query(
        max_length=MAX_QUERY_LENGTH,
        description=(
            "A whole session id finds that session's move chain, as its latest "
            "session; anything else is part of the mentor's or mentee's name or "
            "email, ignoring case."
        ),
    ),
    StorableText,
]
_FROM = Annotated[
    AwareDatetime | None,
    Query(description="Sessions starting at or after this instant, with an offset. Inclusive."),
]
_TO = Annotated[
    AwareDatetime | None,
    Query(description="Sessions starting at or before this instant, with an offset. Inclusive."),
]


def _search(
    q: str | None, date_from: dt.datetime | None, date_to: dt.datetime | None
) -> AdminSessionSearch:
    """The search both reads share; a range that ends before it starts is a 422."""
    if date_from is not None and date_to is not None and date_to < date_from:
        raise ValidationError("`date_to` must not be before `date_from`")
    return AdminSessionSearch.of(q, date_from, date_to)


async def admin_sessions_summary(
    _: QueueViewerDep,
    session: SessionDep,
    q: _Q = None,
    date_from: _FROM = None,
    date_to: _TO = None,
) -> AdminSessionsSummaryRead:
    found = await sessions_summary(
        session, _search(q, date_from, date_to), now=dt.datetime.now(dt.UTC)
    )
    return AdminSessionsSummaryRead.of(found)


def _cursor_key(sort: AdminSessionSort, at: dt.datetime) -> str:
    """The cursor's sort key: the order's name and the last row's instant, so a
    cursor from one order is refused by another."""
    return f"{sort.value}|{at.isoformat()}"


def _cursor_position(sort: AdminSessionSort, cursor: str | None) -> tuple[str, UUID] | None:
    """`_cursor_key`'s inverse: the instant and id to page from, or a 422 for a
    cursor another sort issued."""
    decoded = decode_cursor(cursor)
    if decoded is None:
        return None
    named, _sep, instant = decoded[0].partition("|")
    if named != sort.value:
        raise ValidationError("cursor is not a cursor this endpoint issued")
    return instant, decoded[1]


async def admin_session_rows(
    _: QueueViewerDep,
    session: SessionDep,
    q: _Q = None,
    status: Annotated[SessionStatus | None, Query(description="One status only.")] = None,
    date_from: _FROM = None,
    date_to: _TO = None,
    sort: Annotated[
        AdminSessionSort, Query(description="The order; `newest_booking` by default.")
    ] = AdminSessionSort.NEWEST_BOOKING,
    limit: Annotated[int | None, Query(ge=1, le=MAX_PAGE_SIZE)] = None,
    cursor: Annotated[str | None, Query(description="From a previous `next_cursor`.")] = None,
) -> Page[AdminSessionRowRead]:
    after = _cursor_position(sort, cursor)
    rows, has_more = await session_rows(
        session,
        _search(q, date_from, date_to),
        sort=sort,
        limit=clamp_limit(limit),
        status=status,
        cursor=after,
    )
    # Minted beside the decode, so the two halves of the codec cannot drift.
    next_cursor = (
        encode_cursor(_cursor_key(sort, rows[-1]["sort_key"]), rows[-1]["id"])
        if has_more and rows
        else None
    )
    return Page(data=[AdminSessionRowRead.from_row(row) for row in rows], next_cursor=next_cursor)


async def admin_session(
    session_id: UUID, admin: QueueViewerDep, session: SessionDep
) -> AdminSessionRead:
    """The drawer for any id in a chain, as its latest session; 404 when there
    is none. The intake is the mentor's own read (`session_answers`), as an
    admin, of that latest session."""
    detail = await session_detail(session, session_id)
    if detail is None:
        raise NotFoundError(NO_SUCH_SESSION)
    answers = await session_answers(session, detail["id"], caller_id=admin, caller_is_admin=True)
    return AdminSessionRead.from_detail(detail, answers or [])


AdminSessionsSummaryDep = Annotated[AdminSessionsSummaryRead, Depends(admin_sessions_summary)]
AdminSessionRowsDep = Annotated[Page[AdminSessionRowRead], Depends(admin_session_rows)]
AdminSessionDep = Annotated[AdminSessionRead, Depends(admin_session)]
