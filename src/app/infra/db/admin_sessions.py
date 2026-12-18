"""The admin Sessions page's reads: the status counts and the paged list
(decision 388).

**Every session, for any live admin** (`QueueViewerDep` at the edge): there is
no viewer scope, because the page exists to see all of them. The people are
the session reads' own joins (`session_store.with_people`, `with_parties`), so
a deleted party reads the same nulls here as everywhere.

**Each move chain is one row**, its latest session: a session another was moved
from (`predicates.moved_on`) is in neither the counts nor the list. A search by
id finds the latest session of the chain the id is in.
"""

from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.admin_sessions import (
    RESPOND_SOON,
    STARTING_SOON,
    AdminSessionSearch,
    AdminSessionSort,
)
from app.domain.enums import SessionStatus
from app.infra.db import keyset
from app.infra.db.credit_store import paying_sessions
from app.infra.db.models.sessions import Session, SessionType
from app.infra.db.pending_requests import request_deadline
from app.infra.db.predicates import moved_on, person_like, session_ends
from app.infra.db.session_store import (
    MENTEE_USER,
    MENTOR_USER,
    PARTY_COLUMNS,
    cancelled_by,
    with_parties,
    with_people,
)

__all__ = ["session_rows", "sessions_summary"]


def _sort_key(sort: AdminSessionSort) -> tuple[Any, bool]:
    """The instant ``sort`` orders by, and whether ascending; the id breaks ties
    the same way. `waiting_longest` is the request's deadline
    (`pending_requests.request_deadline`), its start when it has no
    `respond_by`."""
    return {
        AdminSessionSort.NEWEST_BOOKING: (Session.created_at, False),
        AdminSessionSort.OLDEST_BOOKING: (Session.created_at, True),
        AdminSessionSort.WAITING_LONGEST: (request_deadline(), True),
        AdminSessionSort.STARTS_SOONEST: (Session.starts_at, True),
    }[sort]


def _chain_of(session_id: UUID) -> Any:
    """The ids of every session in ``session_id``'s move chain, through
    `credit_store.paying_sessions`, the one statement of a move chain: the
    chain is the sessions sharing its first session (`payer_id`)."""
    chain = paying_sessions(None, name="admin_session_chain")
    first = select(chain.c.payer_id).where(chain.c.session_id == session_id).scalar_subquery()
    return select(chain.c.session_id).where(chain.c.payer_id == first)


def _matching(search: AdminSessionSearch) -> list[Any]:
    """The conditions the counts and the list share. Composed on a statement
    built by `with_people`, whose aliases the person search reads."""
    conditions: list[Any] = [~moved_on()]
    if search.session_id is not None:
        conditions.append(Session.id.in_(_chain_of(search.session_id)))
    elif search.text is not None:
        conditions.append(
            or_(person_like(MENTOR_USER, search.text), person_like(MENTEE_USER, search.text))
        )
    if search.starts_from is not None:
        conditions.append(Session.starts_at >= search.starts_from)
    if search.starts_until is not None:
        conditions.append(Session.starts_at <= search.starts_until)
    return conditions


async def sessions_summary(
    session: AsyncSession, search: AdminSessionSearch, *, now: dt.datetime
) -> dict[str, int]:
    """How many sessions each status holds, the total, and the two tile notes:
    `respond_soon` (waiting on the mentor, its deadline,
    `pending_requests.request_deadline`, within `RESPOND_SOON` or past) and
    `starting_soon` (confirmed, starting within `STARTING_SOON`). One
    statement, so the figures describe the same rows."""

    def count(condition: Any) -> Any:
        return func.count().filter(condition)

    statement = with_people(
        select(
            *(count(Session.status == status).label(status.value) for status in SessionStatus),
            func.count().label("total"),
            count(
                and_(
                    Session.status == SessionStatus.PENDING_MENTOR_APPROVAL,
                    request_deadline() <= now + RESPOND_SOON,
                )
            ).label("respond_soon"),
            count(
                and_(
                    Session.status == SessionStatus.CONFIRMED,
                    Session.starts_at >= now,
                    Session.starts_at <= now + STARTING_SOON,
                )
            ).label("starting_soon"),
        )
    ).where(*_matching(search))
    row = (await session.execute(statement)).mappings().one()
    return {key: int(value) for key, value in row.items()}


async def session_rows(
    session: AsyncSession,
    search: AdminSessionSearch,
    *,
    sort: AdminSessionSort,
    limit: int,
    status: SessionStatus | None = None,
    cursor: tuple[str, UUID] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """One page of the list, in ``sort`` order, and whether another follows.

    ``cursor`` is the last row's `sort_key` and id, already checked against
    ``sort`` at the edge. The page is read one row long, as every keyset list
    here is.
    """
    key, ascending = _sort_key(sort)
    statement = (
        with_parties(
            select(
                Session.id,
                Session.mentor_id,
                Session.mentee_id,
                Session.status,
                Session.session_type_id,
                SessionType.name.label("session_type_name"),
                Session.starts_at,
                session_ends().label("ends_at"),
                Session.duration_minutes,
                Session.created_at.label("requested_at"),
                Session.respond_by,
                Session.meeting_provider,
                Session.rescheduled_from_session_id,
                cancelled_by(admin=True),
                MENTOR_USER.email.label("mentor_email"),
                MENTEE_USER.email.label("mentee_email"),
                *PARTY_COLUMNS,
                key.label("sort_key"),
            )
        )
        .where(*_matching(search))
        .order_by(
            *((key.asc(), Session.id.asc()) if ascending else (key.desc(), Session.id.desc()))
        )
    )
    if status is not None:
        statement = statement.where(Session.status == status)
    if cursor is not None:
        statement = statement.where(keyset.after(key, Session.id, cursor, ascending=ascending))
    rows = [dict(r) for r in (await session.execute(statement.limit(limit + 1))).mappings()]
    return rows[:limit], len(rows) > limit
