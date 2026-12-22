"""Which requests still wait on a mentor's answer, which have lapsed, which
sessions are upcoming — and the caller's counts of each, per role.

**One deadline clause, three readers.** The expiry sweep turns a lapsed request
into `expired`; the mentor's accept and decline refuse one; `/me` counts the
requests still awaiting an answer. Awaiting and lapsed are complements among
`pending_mentor_approval` rows, so they share `_past_deadline` rather than
restating it — a request is never both, and never neither.

**The deadline is `COALESCE(respond_by, starts_at)`.** A request with no
`respond_by` — every migrated one — lapses when its session starts. It used to
never lapse, so a legacy request whose session had long passed counted as
awaiting forever, was never expired, and could still be accepted.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import and_, func, not_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import SessionStatus
from app.infra.db.models.sessions import LIVE_STATUSES, Session
from app.infra.db.session_store import is_a_party

__all__ = [
    "awaiting_mentor",
    "booking_counts",
    "lapsed_request",
    "request_deadline",
    "request_reminder_state",
    "upcoming_session",
]


def request_deadline() -> Any:
    """When a request lapses, in SQL: `domain.sessions.request_deadline`,
    `respond_by` or, with none (every migrated request), the start. The one
    expression the sweep, the decisions, `/me` and the admin Sessions page
    (decision 388) read."""
    return func.coalesce(Session.respond_by, Session.starts_at)


def _past_deadline(now: dt.datetime) -> Any:
    # `domain.sessions.request_deadline` in SQL; pinned by `test_request_deadline`.
    return request_deadline() <= now


def lapsed_request(now: dt.datetime) -> list[Any]:
    """A request the mentor let run past its deadline — the sweep's target."""
    return [Session.status == SessionStatus.PENDING_MENTOR_APPROVAL, _past_deadline(now)]


def awaiting_mentor(now: dt.datetime) -> list[Any]:
    """A request the mentor can still answer."""
    return [Session.status == SessionStatus.PENDING_MENTOR_APPROVAL, not_(_past_deadline(now))]


async def request_reminder_state(
    session: AsyncSession, session_id: UUID, payload: dict[str, Any], now: dt.datetime
) -> Literal["due", "stale"]:
    """Whether a mentee's queued reminder is still worth sending, at the drain.

    Due only while the request still awaits the mentor: one answered, withdrawn
    or lapsed since it was queued would ask the mentor to answer nothing.
    """
    del payload
    found = await session.scalar(
        select(Session.id).where(Session.id == session_id, *awaiting_mentor(now))
    )
    return "due" if found is not None else "stale"


def upcoming_session(now: dt.datetime) -> list[Any]:
    """A confirmed session that has not started yet."""
    return [Session.status == SessionStatus.CONFIRMED, Session.starts_at > now]


async def booking_counts(session: AsyncSession, user_id: UUID, now: dt.datetime) -> dict[str, int]:
    """The caller's four booking counts, one grouped query.

    Each count is scoped to the caller's side of the session in its `FILTER`, so
    a dual-role user's sessions as a mentee never count as their mentoring and
    the reverse. The outer `WHERE` restricts to `LIVE_STATUSES`, the predicate
    of `ix_sessions_mentor_upcoming` and `ix_sessions_mentee_upcoming`, so the
    either-party `OR` can be answered from those two partial indexes.
    """
    mentor, mentee = Session.mentor_id == user_id, Session.mentee_id == user_id
    row = (
        await session.execute(
            select(
                func.count().filter(and_(mentor, *awaiting_mentor(now))).label("mentor_awaiting"),
                func.count().filter(and_(mentor, *upcoming_session(now))).label("mentor_upcoming"),
                func.count().filter(and_(mentee, *awaiting_mentor(now))).label("mentee_awaiting"),
                func.count().filter(and_(mentee, *upcoming_session(now))).label("mentee_upcoming"),
            )
            .select_from(Session)
            .where(is_a_party(user_id), text(LIVE_STATUSES))
        )
    ).one()
    return {key: int(value) for key, value in row._mapping.items()}
