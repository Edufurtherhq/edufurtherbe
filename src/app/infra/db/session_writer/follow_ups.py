"""What follows a session becoming real, or ending — in one place.

**Every way in calls these, never the steps.** Confirmation happens at booking
(an offering that confirms itself) and at `/accept`; an ending at decline,
withdraw, cancel and the expiry sweep. Each of those used to repeat the steps,
and a missed one is how `release_meeting` came to be needed after the fact.

**Each only saves a queued setup** (decisions 401, 402); `set_up_session` makes
the calls afterwards. Every ending queues its own (`transitions`), and so do a
request and an offered time. A confirmation is still a convention (decision
240): whoever confirms a session calls `on_confirmed`.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.domain.attendance import session_ends_at
from app.domain.enums import SessionStatus
from app.domain.notifications import reminders_for
from app.domain.sessions import EXPIRY_GRACE, EXPIRY_KIND, request_deadline
from app.domain.suggestions import SUGGESTION_REMINDER_KIND, suggestion_reminder_at
from app.infra.clients.meetings import (
    CalendarPort,
    RoomsPort,
    calendar_for,
    rooms_for,
)
from app.infra.clients.scheduler import (
    SchedulerPort,
    callback_destination,
    scheduler_for,
)
from app.infra.db.holds import active_hold
from app.infra.db.member_sync import enqueue_member_sync
from app.infra.db.models.sessions import FREES_THE_HOUR, Session
from app.infra.db.models.suggestions import SessionSuggestion
from app.infra.db.pending_requests import upcoming_session
from app.infra.db.session_setups import enqueue_setup
from app.infra.db.session_writer.meetings import (
    make_event,
    make_room,
    may_have_event,
    release_meeting,
    set_venue,
)
from app.infra.db.session_writer.reminders import (
    REMINDER_CALLBACK_PATH,
    schedule_callbacks,
    session_callbacks,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class FollowUps:
    """The adapters and addresses the steps after a confirmation need, wired once."""

    rooms: RoomsPort
    calendar: CalendarPort
    scheduler: SchedulerPort
    #: Where QStash calls back; ``None`` when this service cannot say, and then
    #: no reminder is scheduled.
    callback_url: str | None
    #: The front end's origin, for the link in the calendar invite.
    app_base_url: str


def follow_ups_for(
    settings: Settings,
    *,
    rooms: RoomsPort | None = None,
    calendar: CalendarPort | None = None,
    scheduler: SchedulerPort | None = None,
) -> FollowUps:
    """What `set_up_session` uses, from configuration unless one is given: the
    one wiring for a request, the hourly job and the operator script."""
    return FollowUps(
        rooms=rooms or rooms_for(settings),
        calendar=calendar or calendar_for(settings),
        scheduler=scheduler or scheduler_for(settings),
        callback_url=callback_destination(settings.public_base_url, REMINDER_CALLBACK_PATH),
        app_base_url=settings.app_base_url or "",
    )


async def on_confirmed(session: AsyncSession, session_id: UUID, *, settings: Settings) -> None:
    """Record what a session that is now real is owed, with the confirmation
    itself: its venue, and a queued setup. **Calls nobody**; does not commit.

    `set_up_session` makes the room, the invite and the reminders once this is
    saved (decision 401), so a slow vendor holds no booking open and one that
    fails is asked again.

    **A no-op unless the session is confirmed**, so a booking that waits for
    the mentor can call it too: that request gets both at `/accept`. Telling
    both parties their session is tomorrow, for a request nobody has accepted,
    is the bug the check exists to prevent.
    """
    mentee_id = await session.scalar(
        select(Session.mentee_id).where(
            Session.id == session_id, Session.status == SessionStatus.CONFIRMED
        )
    )
    if mentee_id is None:
        return
    # A first booking is a lifecycle milestone (decision 380).
    await enqueue_member_sync(session, (mentee_id,), settings=settings)
    await set_venue(session, session_id)
    await enqueue_setup(session, session_id)


#: How old a queued setup may be and still count reminders from when it was
#: queued. Within it, a nudge the booking counted as ahead is not dropped as
#: past; a later retry counts from now, so nobody is told "in 5 minutes" late.
SETUP_IS_FRESH = dt.timedelta(minutes=5)


async def set_up_session(
    session: AsyncSession, session_id: UUID, queued_at: dt.datetime, *, follow_ups: FollowUps
) -> bool:
    """Make what a session is owed from Daily, Google and QStash, now that its
    change is saved: read from what it is **now**, so it does not matter which
    change queued it. ``False`` once it is over. Raises `SetupIncompleteError`
    naming what was not made.

    **Commits, and holds no transaction during a call.** Safe to repeat
    (decision 400): what is already there is skipped or read back.
    """
    now = dt.datetime.now(dt.UTC)
    row = (
        await session.execute(
            select(
                Session.status, Session.starts_at, Session.duration_minutes, Session.respond_by
            ).where(Session.id == session_id)
        )
    ).one_or_none()
    if row is None or session_ends_at(row.starts_at, int(row.duration_minutes)) <= now:
        return False
    since = queued_at if now - queued_at <= SETUP_IS_FRESH else now
    undone: list[str] = []
    callbacks: list[tuple[str, dt.datetime]] = []
    if row.status == SessionStatus.CONFIRMED:
        if not await make_room(session, session_id, rooms=follow_ups.rooms):
            undone.append("no video room")
        if not await make_event(
            session,
            session_id,
            calendar=follow_ups.calendar,
            app_base_url=follow_ups.app_base_url,
            now=now,
        ):
            undone.append("no calendar invite")
        callbacks = session_callbacks(row.starts_at, now=since)
    elif row.status == SessionStatus.PENDING_MENTOR_APPROVAL:
        # The deadline's nudges, then **the request's own expiry at it** (owner,
        # 2026-10-13), which the hourly sweep backs up if it is lost.
        deadline = request_deadline(row.respond_by, row.starts_at)
        if deadline > now:
            expiry = (EXPIRY_KIND, deadline + EXPIRY_GRACE)
            callbacks = [*reminders_for(deadline, now=since), expiry]
    elif row.status in FREES_THE_HOUR:
        held_until = await session.scalar(
            select(SessionSuggestion.held_until).where(
                SessionSuggestion.session_id == session_id, *active_hold(now)
            )
        )
        if not await release_meeting(session, session_id, calendar=follow_ups.calendar):
            undone.append("its calendar invite may remain")
        if held_until is not None and (at := suggestion_reminder_at(held_until)) > since:
            callbacks = [(SUGGESTION_REMINDER_KIND, at)]
    await session.commit()
    if callbacks and follow_ups.callback_url:
        # Off the event loop (#370): up to five QStash round trips.
        published = await asyncio.to_thread(
            schedule_callbacks,
            session_id,
            callbacks,
            scheduler=follow_ups.scheduler,
            callback_url=follow_ups.callback_url,
        )
        if published < len(callbacks):
            undone.append(f"{published} of {len(callbacks)} reminders scheduled")
    if undone:
        raise SetupIncompleteError(", ".join(undone))
    return True


class SetupIncompleteError(Exception):
    """A session is still owed something from a vendor; asked again."""


async def migrated_to_confirm(
    session: AsyncSession, *, now: dt.datetime
) -> list[tuple[UUID, dt.datetime]]:
    """Upcoming confirmed sessions the legacy load brought in that the new app
    has never confirmed: ``(id, starts_at)``, soonest first (decision 366).

    A load writes the row but runs none of `on_confirmed`, so such a session has
    no room of its own, no invite and no reminders. **Listed while it has no
    calendar event**, whatever else was made: a rerun is safe (decision 400).
    """
    rows = await session.execute(
        select(Session.id, Session.starts_at)
        .where(
            *upcoming_session(now),
            Session.legacy_bubble_id.is_not(None),
            Session.session_type_id.is_not(None),
            Session.external_calendar_event_id.is_(None),
        )
        .order_by(Session.starts_at, Session.id)
    )
    return [(row.id, row.starts_at) for row in rows]


async def on_ended(session: AsyncSession, session_id: UUID) -> None:
    """Queue the removal of an ended session's calendar event, with the ending
    itself. **Calls nobody**; does not commit. Nothing for a request that was
    never confirmed: it has no event."""
    owed = await session.scalar(
        select(Session.id).where(Session.id == session_id, may_have_event())
    )
    if owed is not None:
        await enqueue_setup(session, session_id)
