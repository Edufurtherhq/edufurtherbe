"""The admin Sessions page's reads: the status counts and the paged list
(decision 388), and one session's drawer (decision 389).

**Every session, for any live admin** (`QueueViewerDep` at the edge): there is
no viewer scope, because the page exists to see all of them. The people are
the session reads' own joins (`session_store.with_people`, `with_parties`), so
a deleted party reads the same nulls here as everywhere.

**Each move chain is one row**, its latest session: a session another was moved
from (`predicates.moved_on`) is in neither the counts nor the list. A search by
id finds the latest session of the chain the id is in. The drawer reads any id,
and its timeline spans the whole chain.
"""

from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import UUID

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.admin_sessions import (
    RESPOND_SOON,
    STARTING_SOON,
    AdminSessionEventKind,
    AdminSessionSearch,
    AdminSessionSort,
    event_kind,
)
from app.domain.enums import SessionRole, SessionStatus
from app.domain.session_minutes import stay_minutes
from app.infra.db import keyset
from app.infra.db.credit_store import paying_sessions
from app.infra.db.missed_reasons import missed_reason_rows
from app.infra.db.models.missed_reasons import SessionMissedReason
from app.infra.db.models.sessions import (
    Session,
    SessionEvent,
    SessionParticipant,
    SessionRoomStay,
    SessionType,
)
from app.infra.db.pending_requests import request_deadline
from app.infra.db.predicates import moved_on, person_like, session_ends
from app.infra.db.session_stats import actor_side
from app.infra.db.session_store import (
    EVENT_COLUMNS,
    MENTEE_USER,
    MENTOR_USER,
    PARTY_COLUMNS,
    cancelled_by,
    party_attendance,
    with_parties,
    with_people,
)

__all__ = ["session_detail", "session_rows", "sessions_summary"]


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


def _chain_of(session_id: UUID, mentee_id: UUID | None = None) -> Any:
    """The ids of every session in ``session_id``'s move chain, through
    `credit_store.paying_sessions`, the one statement of a move chain: the
    chain is the sessions sharing its first session (`payer_id`). A move keeps
    the mentee, so ``mentee_id``, when known, walks only theirs."""
    chain = paying_sessions(mentee_id, name="admin_session_chain")
    first = select(chain.c.payer_id).where(chain.c.session_id == session_id).scalar_subquery()
    return select(chain.c.session_id).where(chain.c.payer_id == first)


def _row_columns() -> tuple[Any, ...]:
    """A list row's columns, which the drawer starts from too, so the two
    describe a session the same way. Composed on `with_parties`."""
    return (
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
    )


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
        with_parties(select(*_row_columns(), key.label("sort_key")))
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


async def session_detail(session: AsyncSession, session_id: UUID) -> dict[str, Any] | None:
    """The drawer for any id in a move chain, or ``None`` when there is no such
    id. **The chain's latest session**, found as the list's `q` finds it
    (`_matching` on the id), so an old id reads the same drawer as the new one.

    The list row's columns plus what was booked (`topic`, `booking_message`),
    the counted minutes, each party's `left_at`, their time in the room and
    their missed reason, and the timeline (`_timeline`) across the session's
    whole move chain. Several statements, each small and keyed; the row is
    read first, so an unknown id costs one.
    """
    row = (
        (
            await session.execute(
                with_parties(
                    select(
                        *_row_columns(),
                        Session.topic,
                        Session.booking_message,
                        Session.measured_minutes,
                        party_attendance(
                            Session.mentor_id, SessionParticipant.left_at, "mentor_left_at"
                        ),
                        party_attendance(
                            Session.mentee_id, SessionParticipant.left_at, "mentee_left_at"
                        ),
                    )
                ).where(*_matching(AdminSessionSearch.of(str(session_id), None, None)))
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        return None
    detail = dict(row)
    # From here on, the chain's latest session, the one the row describes.
    session_id = row["id"]
    # Walked once, over this mentee's sessions only, and read by each statement below.
    chain = list(await session.scalars(_chain_of(session_id, row["mentee_id"])))
    reasons = [
        dict(r)
        for r in (
            await session.execute(missed_reason_rows(SessionMissedReason.session_id.in_(chain)))
        ).mappings()
    ]
    stays = (
        await session.execute(
            select(SessionParticipant.role, SessionRoomStay.joined_at, SessionRoomStay.left_at)
            .join(SessionParticipant, SessionParticipant.id == SessionRoomStay.participant_id)
            # A stay still open has no length yet; the party reads `in_room`.
            .where(
                SessionParticipant.session_id == session_id, SessionRoomStay.left_at.is_not(None)
            )
        )
    ).all()
    for side in SessionRole:
        mine = [(joined, left) for role, joined, left in stays if role == side]
        detail[f"{side.value}_time_in_room_minutes"] = stay_minutes(mine) if mine else None
        detail[f"{side.value}_missed_reason"] = next(
            (r for r in reasons if r["session_id"] == session_id and r["role"] == side.value),
            None,
        )
    detail["events"] = await _timeline(session, chain, reasons)
    return detail


async def _timeline(
    session: AsyncSession, chain: list[UUID], reasons: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Every card of the chain, oldest first: each transition by
    `event_kind`, each party's first Join press, and each missed reason.

    **A move is one card**, at the ending of the session it moved: its own
    times and its successor's. The successor's creation draws nothing
    (`event_kind`); what happens to it afterwards draws as usual.
    """
    # A move ends the session it moves, so each session has one successor.
    successors = {
        moved_from: (moved_to, starts_at)
        for moved_to, moved_from, starts_at in await session.execute(
            select(Session.id, Session.rescheduled_from_session_id, Session.starts_at).where(
                Session.id.in_(chain), Session.rescheduled_from_session_id.is_not(None)
            )
        )
    }
    transitions = (
        await session.execute(
            select(
                *EVENT_COLUMNS,
                Session.id.label("session_id"),
                Session.starts_at,
                Session.rescheduled_from_session_id,
                actor_side(SessionEvent.actor_id, SessionEvent.actor_type).label("actor"),
            )
            .join(Session, Session.id == SessionEvent.session_id)
            .where(SessionEvent.session_id.in_(chain))
        )
    ).mappings()
    cards: list[tuple[Any, str, dict[str, Any]]] = []
    for t in transitions:
        kind = event_kind(
            t["from_status"],
            t["to_status"],
            t["reason_code"],
            starts_a_move=t["rescheduled_from_session_id"] is not None,
        )
        if kind is None:
            continue
        moved_to, moved_starts_at = (
            successors.get(t["session_id"], (None, None))
            if kind is AdminSessionEventKind.MOVED
            else (None, None)
        )
        cards.append(
            _card(
                kind,
                t["actor"],
                t["created_at"],
                t["id"],
                reason_code=t["reason_code"],
                reason_text=t["reason_text"],
                from_starts_at=t["starts_at"] if moved_to else None,
                to_starts_at=moved_starts_at,
                previous_session_id=t["session_id"] if moved_to else None,
                next_session_id=moved_to,
            )
        )
    joins = await session.execute(
        select(SessionParticipant.id, SessionParticipant.role, SessionParticipant.joined_at).where(
            SessionParticipant.session_id.in_(chain), SessionParticipant.joined_at.is_not(None)
        )
    )
    for participant, role, joined_at in joins:
        cards.append(
            _card(AdminSessionEventKind.JOINED, SessionRole(role).value, joined_at, participant)
        )
    moves = await session.execute(
        select(
            Session.id,
            Session.moved_to_meet_at,
            case(
                (Session.moved_to_meet_by == Session.mentor_id, SessionRole.MENTOR.value),
                else_=SessionRole.MENTEE.value,
            ),
        ).where(Session.id.in_(chain), Session.moved_to_meet_at.is_not(None))
    )
    for moved_id, moved_at, by in moves:
        cards.append(_card(AdminSessionEventKind.MOVED_TO_MEET, by, moved_at, moved_id))
    for r in reasons:
        cards.append(
            _card(
                AdminSessionEventKind.MISSED_REASON_GIVEN,
                r["role"],
                r["created_at"],
                f"{r['session_id']}:{r['user_id']}",
                reason_code=r["reason"],
                reason_text=r["note"],
            )
        )
    # The id breaks a tie, so two cards at one instant keep one order.
    cards.sort(key=lambda card: card[:2])
    return [card for _at, _tie, card in cards]


def _card(
    kind: AdminSessionEventKind, actor: str | None, at: Any, tie: Any, **fields: Any
) -> tuple[Any, str, dict[str, Any]]:
    """One card, keyed for the sort by its instant and an id."""
    return at, str(tie), {"kind": kind, "actor": actor, "at": at, **fields}
