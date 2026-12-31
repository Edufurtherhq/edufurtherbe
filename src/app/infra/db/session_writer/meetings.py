"""The room a confirmed session happens in: provisioning it, and releasing
it when the session will not happen.
"""

from __future__ import annotations

import asyncio
import logging
from enum import StrEnum
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.attendance import (
    CALL_GRACE_CEILING,
    DOOR_STATUSES,
    JOIN_LEAD_CEILING,
    door_window,
)
from app.domain.emails import calendar_invite_address
from app.domain.enums import (
    ConferencingProvider,
    MeetingProvider,
    SessionStatus,
)
from app.domain.meetings import plan_for
from app.domain.messages import session_page_url
from app.infra.clients.meetings import (
    CalendarAccessRevokedError,
    CalendarPort,
    RoomsPort,
    VenueUnavailableError,
    room_name,
)
from app.infra.db.models.sessions import (
    Session,
)
from app.infra.db.models.user import User
from app.infra.db.predicates import LIVE
from app.infra.db.session_type_store import resolve_venue

logger = logging.getLogger(__name__)


class ReleaseOutcome(StrEnum):
    """What `release_meeting` did with a session's calendar event."""

    #: The session carried no event.
    NOTHING = "nothing"
    #: The event is gone and its id cleared.
    RELEASED = "released"
    #: The calendar refused; the id is kept for a later run.
    KEPT = "kept"
    #: The platform's own Google grant is dead; the id is kept, and no other
    #: release can succeed until the grant is replaced.
    REVOKED = "revoked"


async def provision_meeting(
    session: AsyncSession,
    session_id: UUID,
    *,
    rooms: RoomsPort,
    calendar: CalendarPort,
    app_base_url: str,
) -> None:
    """Give a newly confirmed session somewhere to meet. Does not commit.

    ``app_base_url`` builds the session page the calendar invite links to (#389);
    empty, and the invite goes out with no link rather than a venue's.

    **Called at confirmation, which is two places rather than one:** booking, for
    an offering that auto-confirms, and ``/accept`` for one that does not. The
    model has always said the link is generated per session at confirmation —
    *"a static personal room means back-to-back sessions share it and an early
    joiner walks into the previous one"* — and until now nothing generated it.

    **The provider decides two independent things**, and `plan_for` holds the
    table because a reader who assumes *needs a room* and *wants a conference*
    are opposites gets Meet right and Daily wrong. Meet's link is a property of
    the calendar event; Daily's room is its own object created first; a custom
    venue is a URL that already exists.

    **A failure here does not fail the booking.** The session exists, the slot is
    held, and a link can be minted later — where refusing the booking because a
    third party was slow loses something that cannot be recovered. So the room
    and calendar calls are attempted and their absence is left as a null column
    rather than raised, which is also exactly what happens today with the null
    adapters wired.
    """
    row = (
        (
            await session.execute(
                select(
                    Session.status,
                    Session.session_type_id,
                    Session.starts_at,
                    Session.duration_minutes,
                    Session.meeting_url,
                    Session.external_room_id,
                    Session.mentee_id,
                    Session.mentor_id,
                ).where(Session.id == session_id)
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None or row["session_type_id"] is None:
        return
    # **The guard lives here, not at the two call sites.** Booking calls this
    # for every session and only some of them confirm, so a check at the caller
    # is a check somebody has to remember twice — and the cost of forgetting is
    # a room minted for a request that may be declined, which on a metered
    # provider is a room somebody pays for. Caught by a test asserting a pending
    # request gets nothing, which the first version of this failed.
    if SessionStatus(row["status"]) is not SessionStatus.CONFIRMED:
        return

    found = await session.execute(
        # `LIVE`: a party who has deleted their account is invisible, so their
        # retained address never reaches Google (Codex on #390).
        select(User.id, User.email).where(User.id.in_((row["mentee_id"], row["mentor_id"])), LIVE)
    )
    emails: dict[UUID, str] = dict(found.tuples().all())

    resolved = await resolve_venue(session, row["session_type_id"])
    if resolved is None:  # pragma: no cover - the offering was just booked
        return
    provider, custom_url = resolved
    plan = plan_for(provider)

    meeting_url: str | None = custom_url if plan.reuses_a_static_room else row["meeting_url"]
    # **A room of ours from an earlier try is kept, or its address is dropped
    # with it.** A second try whose room call fails must not lose the first's
    # room; and a venue that needs none must not hand out that room's bare URL,
    # which nobody can open without a token.
    external_room_id: str | None = None
    if row["external_room_id"] == room_name(str(session_id), ConferencingProvider.DAILY):
        if plan.needs_room:
            external_room_id = row["external_room_id"]
        elif not plan.reuses_a_static_room:
            meeting_url = None
    external_event_id: str | None = None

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
        row["starts_at"],
        int(row["duration_minutes"]),
        opens_before=JOIN_LEAD_CEILING,
        closes_after=CALL_GRACE_CEILING,
    )
    # **Every provider call off the event loop** (#370): these are blocking
    # HTTP round trips inside a booking or an accept, and on the loop each one
    # would hold every other request the worker is serving.
    try:
        if plan.needs_room:
            room = await asyncio.to_thread(
                rooms.create,
                name=room_name(str(session_id), provider),
                opens_at=opens,
                closes_at=closes,
            )
            meeting_url, external_room_id = room.url, room.external_id
    except (VenueUnavailableError, NotImplementedError) as exc:
        logger.info("no room for session %s: %s", session_id, exc)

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
                for address in (emails.get(row["mentee_id"]), emails.get(row["mentor_id"]))
            ),
            starts_at=row["starts_at"],
            duration_minutes=int(row["duration_minutes"]),
            summary="EduFurther session",
            # **The session page, never the venue** (#389): the page the emails
            # link to, where Join is pressed and recorded. A Daily room's URL
            # went here, and Daily refuses a bare room URL without a token.
            join_url=session_page_url(app_base_url, str(session_id)),
        )
    except (VenueUnavailableError, NotImplementedError) as exc:
        logger.info("no calendar event for session %s: %s", session_id, exc)
        event = None

    if event is not None:
        # A Meet session has no link yet: it is patched onto this event at the
        # last reminder, or at the first press of Join (#384, `add_meet_link`).
        external_event_id = event.external_id

    await session.execute(
        update(Session)
        .where(Session.id == session_id)
        .values(
            meeting_provider=MeetingProvider(str(provider)),
            meeting_url=meeting_url,
            external_room_id=external_room_id,
            external_calendar_event_id=external_event_id,
        )
    )


async def add_meet_link(
    session: AsyncSession, session_id: UUID, *, calendar: CalendarPort
) -> str | None:
    """Patch the Meet onto a session's calendar event, and store its link (#384).
    Returns the session's link, or ``None`` if it has none. Does not commit.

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
    # `plan_for` says which venue Google makes the conference for. A provider
    # outside the plan's enum (a legacy `zoom` session) gets nothing.
    if (
        row is None
        or row["meeting_provider"] not in ConferencingProvider
        or not plan_for(ConferencingProvider(row["meeting_provider"])).wants_conference
    ):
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


async def release_meeting(
    session: AsyncSession, session_id: UUID, *, calendar: CalendarPort
) -> ReleaseOutcome:
    """Remove the calendar event a session no longer needs. Does not commit.

    **The partner fix to `provision_meeting`, and it was missing.**
    `external_calendar_event_id` was written by provisioning and read by
    nobody — harmless while no event was ever created, and a live defect the
    moment one is: a cancelled session would leave a meeting sitting in both
    parties' calendars forever, with an invitation nobody withdrew.

    Called from every path that ends a session before it happens — declined,
    withdrawn, cancelled, expired — but **not** from `completed` or `no_show`,
    where the session did take place or its time has passed and the event is a
    true record of what was scheduled.

    **A failure does not fail the transition**, for the reason every venue call
    in this module gives: the session is already off, and refusing to record
    that because a third party was slow would leave the two facts disagreeing.
    A stale event is recoverable by hand; a session that is cancelled in Google
    and confirmed here is not.
    """
    external_id = (
        await session.execute(
            select(Session.external_calendar_event_id).where(Session.id == session_id)
        )
    ).scalar_one_or_none()
    if not external_id:
        return ReleaseOutcome.NOTHING

    try:
        await asyncio.to_thread(calendar.cancel_event, str(external_id))
    except CalendarAccessRevokedError:
        # A warning, unlike a refusal: the grant will not come back on its own.
        logger.warning(
            "platform calendar access revoked; event for session %s not removed",
            session_id,
        )
        return ReleaseOutcome.REVOKED
    except (VenueUnavailableError, NotImplementedError) as exc:
        logger.info("calendar event for session %s not removed: %s", session_id, exc)
        return ReleaseOutcome.KEPT

    # Cleared only on success, so a failed removal leaves the id in place and
    # the hourly `retry_releases` tries again (#423) — where clearing it
    # regardless would lose the only handle on an event still in somebody's
    # calendar.
    await session.execute(
        update(Session).where(Session.id == session_id).values(external_calendar_event_id=None)
    )
    return ReleaseOutcome.RELEASED
