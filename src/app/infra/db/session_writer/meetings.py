"""Where a confirmed session is held: deciding it, making what it needs at
Daily and Google, and releasing that when the session will not happen.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.domain.attendance import (
    CALL_GRACE_CEILING,
    DOOR_STATUSES,
    JOIN_LEAD_CEILING,
    door_window,
    session_ends_at,
)
from app.domain.emails import calendar_invite_address
from app.domain.enums import (
    ConferencingProvider,
    MeetingProvider,
    SessionStatus,
)
from app.domain.meetings import MeetingPlan, plan_for
from app.domain.messages import session_page_url
from app.infra.clients.meetings import (
    CalendarAccessRevokedError,
    CalendarPort,
    NullCalendar,
    NullRooms,
    RoomsPort,
    VenueUnavailableError,
    event_id,
    room_name,
)
from app.infra.db.models.platform import OutboxEvent
from app.infra.db.models.sessions import (
    FREES_THE_HOUR,
    Session,
)
from app.infra.db.models.user import User
from app.infra.db.predicates import LIVE
from app.infra.db.session_setups import enqueue_setup, unfinished_setup
from app.infra.db.session_type_store import resolve_venue

logger = logging.getLogger(__name__)


async def set_venue(session: AsyncSession, session_id: UUID) -> None:
    """Fix where a newly confirmed session is held. Does not commit.

    **The venue is decided once, with the confirmation** (decision 401): its
    type and, for a mentor's own link, the address. What a vendor has to make is
    made after the save, from the type stored here, so a retry an hour later
    never follows an offering the mentor has since changed.

    Whatever the row carried is replaced: the legacy load leaves a mentor's
    personal room there, reused across sessions. **A room of ours is kept** while
    the venue still needs one, and otherwise its address goes with it, since
    nobody can open that without a token.
    """
    row = (
        await session.execute(
            select(Session.session_type_id, Session.meeting_url, Session.external_room_id).where(
                Session.id == session_id
            )
        )
    ).one_or_none()
    if row is None or row.session_type_id is None:
        return
    resolved = await resolve_venue(session, row.session_type_id)
    if resolved is None:  # pragma: no cover - the offering was just booked
        return
    provider, custom_url = resolved
    plan = plan_for(provider)
    keeps_room = plan.needs_room and row.external_room_id == room_name(
        str(session_id), ConferencingProvider.DAILY
    )
    link = custom_url if plan.reuses_a_static_room else None
    await session.execute(
        update(Session)
        .where(Session.id == session_id)
        .values(
            meeting_provider=MeetingProvider(str(provider)),
            meeting_url=row.meeting_url if keeps_room else link,
            external_room_id=row.external_room_id if keeps_room else None,
        )
    )


def _plan(provider: str | None) -> MeetingPlan | None:
    """What a session's stored venue needs made. ``None`` for one with no venue
    yet, or a legacy one outside the plan's enum (`zoom`), which gets nothing."""
    if provider is None or provider not in ConferencingProvider:
        return None
    return plan_for(ConferencingProvider(provider))


async def make_room(session: AsyncSession, session_id: UUID, *, rooms: RoomsPort) -> bool:
    """Make a session's private video room, if it needs one and has none.
    ``False`` when Daily did not make it. **Commits**, before Daily is called
    and after: no transaction waits on it.

    **Every provider call here is off the event loop** (#370): it is a blocking
    HTTP round trip, and on the loop it would hold every other request.
    """
    row = (
        await session.execute(
            select(
                Session.status,
                Session.meeting_provider,
                Session.external_room_id,
                Session.starts_at,
                Session.duration_minutes,
            ).where(Session.id == session_id)
        )
    ).one_or_none()
    await session.commit()
    if row is None or row.external_room_id or SessionStatus(row.status) not in DOOR_STATUSES:
        return True
    plan = _plan(row.meeting_provider)
    if plan is None or not plan.needs_room or isinstance(rooms, NullRooms):
        return True
    # The room is open exactly as long as the door: from the join window opening
    # to the session's end. One definition, so a door is never issued onto a
    # room that has closed or not yet opened.
    # **The room opens at the ceiling, not at the configured lead** (Codex on
    # #391). A room's opening is fixed when it is made, so one carrying the
    # setting would strand every existing room when the setting is raised. The
    # room is private and admits nobody without a token, and each token carries
    # the configured lead, so the token decides and a changed setting applies
    # to every session at once.
    opens, closes = door_window(
        row.starts_at,
        int(row.duration_minutes),
        opens_before=JOIN_LEAD_CEILING,
        closes_after=CALL_GRACE_CEILING,
    )
    try:
        room = await asyncio.to_thread(
            rooms.create,
            name=room_name(str(session_id), plan.provider),
            opens_at=opens,
            closes_at=closes,
        )
    except (VenueUnavailableError, NotImplementedError) as exc:
        logger.info("no room for session %s: %s", session_id, exc)
        return False
    # Only while it is still held there: a move to Meet meanwhile stands.
    await session.execute(
        update(Session)
        .where(
            Session.id == session_id,
            Session.meeting_provider == row.meeting_provider,
        )
        .values(meeting_url=room.url, external_room_id=room.external_id)
    )
    await session.commit()
    return True


async def make_event(
    session: AsyncSession,
    session_id: UUID,
    *,
    calendar: CalendarPort,
    app_base_url: str,
    now: dt.datetime,
) -> bool:
    """Put a confirmed session on both parties' calendars, unless it is there.
    ``False`` when Google did not. **Commits**, before Google is called and after.

    ``app_base_url`` builds the session page the invite links to (#389); empty,
    and it goes out with no link rather than a venue's. Nothing is made for a
    session already over, which would invite both to an hour gone by.

    **A session ended while Google answered loses its event again**: whoever
    ended it found no event to remove. Its removal is queued as well, whether or
    not Google answered, for a refusal or an answer that was lost.
    """
    row = (
        await session.execute(
            select(
                Session.status,
                Session.meeting_provider,
                Session.external_calendar_event_id,
                Session.starts_at,
                Session.duration_minutes,
                Session.mentee_id,
                Session.mentor_id,
            ).where(Session.id == session_id)
        )
    ).one_or_none()
    emails: dict[UUID, str] = {}
    if row is not None:
        found = await session.execute(
            # `LIVE`: a party who has deleted their account is invisible, so their
            # retained address never reaches Google (Codex on #390).
            select(User.id, User.email).where(User.id.in_((row.mentee_id, row.mentor_id)), LIVE)
        )
        emails = dict(found.tuples().all())
    await session.commit()
    if (
        row is None
        or row.external_calendar_event_id
        or SessionStatus(row.status) is not SessionStatus.CONFIRMED
        or _plan(row.meeting_provider) is None
        or session_ends_at(row.starts_at, int(row.duration_minutes)) <= now
    ):
        return True
    try:
        event = await asyncio.to_thread(
            calendar.create_event,
            organiser_id=str(session_id),
            # **Both parties** (ADR 0012, #389). This invited the mentee alone,
            # under a comment claiming the mentor "is told through the
            # platform": mentors never had sessions on their own calendar, and
            # on Meet an uninvited mentor knocks with nobody present to admit
            # them.
            # **As Google knows them** (decision 357): a Gmail "+" alias is
            # invited as the account's address, or Meet keeps them waiting.
            attendee_emails=tuple(
                calendar_invite_address(address) if address else ""
                for address in (emails.get(row.mentee_id), emails.get(row.mentor_id))
            ),
            starts_at=row.starts_at,
            duration_minutes=int(row.duration_minutes),
            summary="EduFurther session",
            # **The session page, never the venue** (#389): the page the emails
            # link to, where Join is pressed and recorded. A Daily room's URL
            # went here, and Daily refuses a bare room URL without a token.
            join_url=session_page_url(app_base_url, str(session_id)),
        )
    except (VenueUnavailableError, NotImplementedError) as exc:
        logger.info("no calendar event for session %s: %s", session_id, exc)
        status = await session.scalar(select(Session.status).where(Session.id == session_id))
        if status in FREES_THE_HOUR:
            await enqueue_setup(session, session_id)
        await session.commit()
        return False
    if event is None:  # No calendar configured: nothing to retry.
        return True
    # A Meet session has no link yet: it is patched onto this event at the last
    # reminder, or at the first press of Join (#384, `add_meet_link`).
    status = await session.scalar(
        update(Session)
        .where(Session.id == session_id)
        .values(external_calendar_event_id=event.external_id)
        .returning(Session.status)
    )
    if status in FREES_THE_HOUR:
        await enqueue_setup(session, session_id)
    await session.commit()
    if status in FREES_THE_HOUR:
        return await release_meeting(session, session_id, calendar=calendar)
    return True


async def make_way_in(
    session: AsyncSession,
    session_id: UUID,
    *,
    rooms: RoomsPort,
    calendar: CalendarPort,
    app_base_url: str,
    now: dt.datetime,
) -> dict[str, Any]:
    """Make now what a session with no link still lacks, for a party at its door:
    the Daily room, or the Meet and the event it hangs on. **Commits.** Returns
    the session's ``meeting_url`` and ``external_room_id`` as they stand.

    The setup after a booking normally made them already (decision 401); this is
    for the party who arrives first, or after it failed.
    """
    await make_room(session, session_id, rooms=rooms)
    provider = await session.scalar(
        select(Session.meeting_provider).where(Session.id == session_id)
    )
    if (plan := _plan(provider)) is not None and plan.wants_conference:
        await make_event(session, session_id, calendar=calendar, app_base_url=app_base_url, now=now)
        await add_meet_link(session, session_id, calendar=calendar)
    venue = await session.execute(
        select(Session.meeting_url, Session.external_room_id).where(Session.id == session_id)
    )
    found = dict(venue.mappings().one())
    await session.commit()
    return found


async def add_meet_link(
    session: AsyncSession, session_id: UUID, *, calendar: CalendarPort
) -> str | None:
    """Patch the Meet onto a session's calendar event, and store its link (#384).
    Returns the session's link, or ``None`` if it has none. **Commits**, before
    Google is called and after.

    **Late, on purpose.** The event is made with no conference, so until now
    the only way in was the session page, where pressing Join is recorded. Called
    at the last reminder and at a press of Join or the door, whichever is first:
    the join window opens before that reminder, and a press also retries a patch
    that failed.

    **Only a Meet session that can be entered and has an event but no link.**
    Daily and custom venues have their own; a called-off session gets nothing;
    a session booked before #384 already carries its link.

    The session's id is the request id, so two parties pressing Join together
    get one Meet, not two; and the write only fills an empty column, so the
    first link stored is the one everybody is handed.
    """
    row = (
        (
            await session.execute(
                select(
                    Session.status,
                    Session.meeting_provider,
                    Session.meeting_url,
                    Session.external_calendar_event_id,
                ).where(Session.id == session_id)
            )
        )
        .mappings()
        .one_or_none()
    )
    await session.commit()
    # The plan says which venue Google makes the conference for.
    if row is None or (plan := _plan(row["meeting_provider"])) is None or not plan.wants_conference:
        return None
    if row["meeting_url"]:
        return str(row["meeting_url"])
    if SessionStatus(row["status"]) not in DOOR_STATUSES or not row["external_calendar_event_id"]:
        return None
    try:
        link = await patch_meet(calendar, str(row["external_calendar_event_id"]), session_id)
    except (VenueUnavailableError, NotImplementedError) as exc:
        # **Refused, but perhaps beaten to it**: Google rate-limits a second
        # write to one event (#402's spike), so the party who pressed Join a
        # moment later is refused while the first stores the Meet. Theirs is
        # this session's link too, so hand it over rather than nothing.
        logger.info("no Meet for session %s from this call: %s", session_id, exc)
        return await _stored_link(session, session_id)
    await session.execute(
        update(Session)
        .where(Session.id == session_id, Session.meeting_url.is_(None))
        .values(meeting_url=link)
    )
    await session.commit()
    return await _stored_link(session, session_id)


async def patch_meet(calendar: CalendarPort, event_id: str, session_id: UUID) -> str:
    """Add a Meet to a session's calendar event and return its link: the one
    Google call behind a late Meet and a move to Meet (decision 392).

    **The session's id is the request id**, so a repeat, or two parties at
    once, is the same Meet rather than a second. **Off the event loop**: an
    HTTP call that may wait out a `pending` conference, inside a request.
    Raises `VenueUnavailableError` (or `NotImplementedError` unwired).
    """
    return await asyncio.to_thread(calendar.add_conference, event_id, request_id=str(session_id))


async def _stored_link(session: AsyncSession, session_id: UUID) -> str | None:
    """The link on the session now: the first one stored is everybody's."""
    stored = await session.scalar(select(Session.meeting_url).where(Session.id == session_id))
    return str(stored) if stored else None


def may_have_event() -> ColumnElement[bool]:
    """Whether a session can have a calendar event: one is stored, or it was
    confirmed, so one may have been made and the answer lost."""
    return or_(
        Session.meeting_provider.is_not(None), Session.external_calendar_event_id.is_not(None)
    )


async def release_meeting(
    session: AsyncSession, session_id: UUID, *, calendar: CalendarPort
) -> bool:
    """Remove the calendar event a session that ended before it happened no
    longer needs. ``False`` when it may still be there. **Commits**, before
    Google is called and after.

    By the id stored, or else by the id it would have (`event_id`): Google may
    have made it and the answer been lost, and one that never existed counts as
    removed. With no calendar configured nothing can be removed, so a stored id
    is kept.

    **A moved session's waits while the new one's is still to be made**, so
    neither party is left with no invite at all while Google is down.

    Not for `completed` or `no_show`: that event is a true record.
    """
    moved_to = aliased(Session)
    row = (
        await session.execute(
            select(
                Session.external_calendar_event_id,
                may_have_event().label("may_have_event"),
                exists()
                .where(
                    moved_to.rescheduled_from_session_id == session_id,
                    moved_to.status == SessionStatus.CONFIRMED,
                    moved_to.external_calendar_event_id.is_(None),
                    OutboxEvent.entity_id == moved_to.id,
                    unfinished_setup(),
                )
                .label("replacement_waits"),
            ).where(Session.id == session_id)
        )
    ).one()
    await session.commit()
    stored = row.external_calendar_event_id
    if not row.may_have_event:
        return True
    if isinstance(calendar, NullCalendar):
        return not stored
    if row.replacement_waits:
        return False
    try:
        await asyncio.to_thread(calendar.cancel_event, str(stored or event_id(str(session_id))))
    except CalendarAccessRevokedError:
        # A warning, unlike a refusal: the grant will not come back on its own.
        logger.warning(
            "platform calendar access revoked; event for session %s not removed",
            session_id,
        )
        return False
    except (VenueUnavailableError, NotImplementedError) as exc:
        logger.info("calendar event for session %s not removed: %s", session_id, exc)
        return False

    # Cleared only on success: until then it is the handle on an event still in
    # somebody's calendar.
    await session.execute(
        update(Session).where(Session.id == session_id).values(external_calendar_event_id=None)
    )
    await session.commit()
    return True
