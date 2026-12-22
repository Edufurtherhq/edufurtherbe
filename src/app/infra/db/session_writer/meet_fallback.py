"""Moving a Daily session that will not open to Google Meet (decision 392).

Daily Prebuilt can close within seconds without letting somebody in, and the
exit sends them back to the session page, where they press Join again: the
20 Dec loop. Once a party has entry trouble either party may move the session
to a Meet on the calendar event both were invited to. Two steps around the
Google call, so no transaction is open while Google answers.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import false, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NoEntryTroubleError, NoMeetFallbackError
from app.domain.attendance import entry_trouble_applies, has_entry_trouble
from app.domain.enums import MeetingProvider, SessionParty, SessionStatus
from app.domain.notifications import Channel
from app.domain.push import SessionAlert
from app.domain.sessions import other_party
from app.infra.db.models.sessions import Session, SessionParticipant
from app.infra.db.outbox import enqueue
from app.infra.db.room_stays import in_room
from app.infra.db.session_stats import party_column
from app.infra.db.session_store import is_a_party, party_attendance
from app.infra.db.session_writer.attendance import entry_row, join_closes_sql


@dataclass(frozen=True, slots=True)
class MovePlan:
    """What the move needs after its checks: the caller's venue row, and the
    calendar event to add a Meet to, or `None` when it has moved already."""

    row: dict[str, Any]
    event_id: str | None


async def plan_move_to_meet(
    session: AsyncSession,
    session_id: UUID,
    actor_id: UUID,
    *,
    now: dt.datetime,
    opens_before: dt.timedelta,
    closes_after: dt.timedelta,
) -> MovePlan:
    """The move's checks. Writes nothing.

    The door's own checks first (`entry_row`: scoped to the caller, so a
    stranger gets 404). A session already moved is handed its Meet whoever
    asks, which is how the second party pressing it lands on the same Meet.
    Otherwise `entry_trouble_applies` (a confirmed Daily session, arrivals
    open) and a party with entry trouble, else `NoEntryTroubleError`; and a
    calendar event, else `NoMeetFallbackError`.
    """
    row = await entry_row(
        session,
        session_id,
        actor_id,
        now=now,
        opens_before=opens_before,
        closes_after=closes_after,
    )
    if row["moved_to_meet_at"] is not None:
        return MovePlan(row, None)
    applies = entry_trouble_applies(
        status=row["status"],
        provider=row["meeting_provider"],
        has_room=bool(row["external_room_id"]),
        starts_at=row["starts_at"],
        duration_minutes=int(row["duration_minutes"]),
        now=now,
        opens_before=opens_before,
    )
    if not applies or not await _someone_stuck(session, session_id, actor_id, now):
        raise NoEntryTroubleError("nobody is stuck getting into this session's call")
    if not row["external_calendar_event_id"]:
        raise NoMeetFallbackError("this session has no calendar event to add a Meet to")
    return MovePlan(row, str(row["external_calendar_event_id"]))


async def _someone_stuck(
    session: AsyncSession, session_id: UUID, actor_id: UUID, now: dt.datetime
) -> bool:
    """Whether either party has entry trouble now, by `has_entry_trouble`, from
    the columns and the `in_room` the session read shows, so the offer and the
    move judge alike."""
    columns = [
        column
        for role in SessionParty
        for side in (party_column(role),)
        for column in (
            party_attendance(side, SessionParticipant.entry_attempts, f"{role}_presses"),
            party_attendance(side, SessionParticipant.entry_pending_since, f"{role}_since"),
            party_attendance(side, SessionParticipant.call_trouble_type, f"{role}_reported"),
            in_room(side, f"{role}_in_room", party_left=false()),
        )
    ]
    row = (
        await session.execute(
            select(*columns).where(Session.id == session_id, is_a_party(actor_id))
        )
    ).one()
    return any(
        has_entry_trouble(
            presses=row[i] or 0,
            pending_since=row[i + 1],
            reported=row[i + 2],
            in_room=bool(row[i + 3]),
            now=now,
        )
        for i in (0, 4)
    )


async def move_to_meet(
    session: AsyncSession,
    session_id: UUID,
    actor_id: UUID,
    *,
    plan: MovePlan,
    link: str,
    now: dt.datetime,
) -> tuple[dict[str, Any], str | None]:
    """Switch the session to the Meet `link` Google just added. Returns the
    caller's venue row as it now reads, and the session's link. Does not commit.

    **Once.** The switch is one conditional `UPDATE`, scoped to the caller, on
    a session not moved yet, still `confirmed` and with arrivals still open
    (re-checked: the plan's transaction ended before Google answered, and
    settlement may start once arrivals close). Of two parties moving at once one
    switches and the other finds it moved: one Meet (the request id), one push,
    to the other party, who may be sitting in the Daily room. **No earlier
    press is counted** (owner, 2026-12-21): each party arrives on Meet by
    pressing Join there, as on any Meet session, so faking trouble buys nothing.
    A party Daily already saw stays attended. Not switched and not moved is
    `NoEntryTroubleError`, so nobody is handed the bare Daily room.
    """
    switched = await session.scalar(
        update(Session)
        .where(
            Session.id == session_id,
            Session.moved_to_meet_at.is_(None),
            Session.status == SessionStatus.CONFIRMED,
            join_closes_sql() > now,
            is_a_party(actor_id),
        )
        .values(
            meeting_provider=MeetingProvider.GOOGLE_MEET,
            meeting_url=link,
            moved_to_meet_at=now,
            moved_to_meet_by=actor_id,
        )
        .returning(Session.id)
    )
    if switched is None:
        moved = await session.scalar(
            select(Session.moved_to_meet_at).where(Session.id == session_id, is_a_party(actor_id))
        )
        if moved is None:
            raise NoEntryTroubleError("arrivals closed or the session changed; it was not moved")
    else:
        row = plan.row
        await enqueue(
            session,
            SessionAlert.MOVED_TO_MEET,
            entity_type="session",
            entity_id=session_id,
            recipient_ids=(
                other_party(
                    mentor_id=row["mentor_id"], mentee_id=row["mentee_id"], actor_id=actor_id
                )[0],
            ),
            channel=Channel.PUSH,
        )
    return await moved_venue(session, session_id, plan.row)


async def moved_venue(
    session: AsyncSession, session_id: UUID, row: dict[str, Any]
) -> tuple[dict[str, Any], str | None]:
    """The caller's venue row with the session's venue as stored now, and its link."""
    provider, url = (
        await session.execute(
            select(Session.meeting_provider, Session.meeting_url).where(Session.id == session_id)
        )
    ).one()
    return row | {"meeting_provider": provider, "meeting_url": url}, url
