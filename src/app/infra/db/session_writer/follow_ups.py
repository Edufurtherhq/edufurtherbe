"""What follows a session becoming real, or ending — in one place.

**Every way in calls these, never the steps.** Confirmation happens at booking
(an offering that confirms itself) and at `/accept`; an ending at decline,
withdraw, cancel and the expiry sweep. Each of those used to repeat the steps,
and a missed one is how `release_meeting` came to be needed after the fact.

**A convention, not a guarantee** (decision 240): `book_session` and
`transition` change the status and their callers run these, so a new way in —
an admin cancel, a reschedule — must call them too. The steps themselves are not
exported from the package, so reaching past these takes a deliberate import.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.domain.attendance import session_ends_at
from app.domain.availability import LONGEST_SESSION
from app.domain.enums import SessionStatus
from app.domain.notifications import session_reminders_for
from app.infra.clients.meetings import (
    CalendarPort,
    NullCalendar,
    RoomsPort,
    calendar_for,
    rooms_for,
)
from app.infra.clients.scheduler import (
    SchedulerPort,
    callback_destination,
    scheduler_for,
)
from app.infra.db.member_sync import enqueue_member_sync
from app.infra.db.models.sessions import FREES_THE_HOUR, Session
from app.infra.db.pending_requests import upcoming_session
from app.infra.db.predicates import session_ends
from app.infra.db.session_setups import enqueue_setup
from app.infra.db.session_writer.meetings import (
    ReleaseOutcome,
    make_event,
    make_room,
    release_meeting,
    set_venue,
    withdraw_event,
)
from app.infra.db.session_writer.reminders import (
    REMINDER_CALLBACK_PATH,
    schedule_session_reminders,
)
from app.infra.pacing import Deadline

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
    """Make a confirmed session's room and invite, and schedule its reminders:
    the calls `on_confirmed` left for after the save. ``False`` when it has
    ended or is over. Raises `SetupIncompleteError` naming what was not made.

    **Commits, and holds no transaction during a call.** Safe to repeat
    (decision 400): what is already there is skipped or read back.
    """
    now = dt.datetime.now(dt.UTC)
    row = (
        await session.execute(
            select(Session.status, Session.starts_at, Session.duration_minutes).where(
                Session.id == session_id
            )
        )
    ).one_or_none()
    if row is None or session_ends_at(row.starts_at, int(row.duration_minutes)) <= now:
        return False
    if row.status != SessionStatus.CONFIRMED:
        if row.status in FREES_THE_HOUR and not await withdraw_event(
            session, session_id, calendar=follow_ups.calendar
        ):
            raise SetupIncompleteError("its calendar invite may remain")
        return False
    starts_at = row.starts_at
    undone = []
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
    since = queued_at if now - queued_at <= SETUP_IS_FRESH else now
    # Off the event loop (#370): four QStash round trips.
    published = await asyncio.to_thread(
        schedule_session_reminders,
        session_id,
        starts_at,
        scheduler=follow_ups.scheduler,
        callback_url=follow_ups.callback_url or "",
        now=since,
    )
    owed = len(session_reminders_for(starts_at, now=since))
    if follow_ups.callback_url and published < owed:
        undone.append(f"{published} of {owed} reminders scheduled")
    if undone:
        raise SetupIncompleteError(", ".join(undone))
    return True


class SetupIncompleteError(Exception):
    """A confirmed session still lacks something a vendor makes; asked again."""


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


async def on_ended(
    session: AsyncSession, session_id: UUID, *, calendar: CalendarPort
) -> ReleaseOutcome:
    """An ended session leaves no live event in either party's calendar.
    Does not commit."""
    return await release_meeting(session, session_id, calendar=calendar)


#: How many ended sessions one settlement run retries at most (#423).
RELEASE_RETRIES_PER_RUN = 5


async def _unreleased(
    session: AsyncSession, *, now: dt.datetime, untouched_since: dt.datetime, limit: int
) -> list[UUID]:
    """Ended sessions that kept their event and have not yet run their course,
    in a random order.

    **Ended is `FREES_THE_HOUR`**: exactly the statuses whose transitions call
    `on_ended`, and not `completed` or `no_show`, whose event is a true record.

    **Until the session would have ended.** The invite still tells both parties
    the hour is on, even after the start; once the session's window has closed
    nobody can turn up, and deleting the event would email both a cancellation
    of something already over (every migrated ended session with an event id
    would get one).

    **Untouched since the run began**, so a row this run's own ending just
    tried is not tried twice.

    **Random, not soonest first.** With a fixed bound, events Google always
    refuses would hold every slot of an ordered queue until their sessions
    ended; drawn at random, every candidate gets a turn.
    """
    ends_at = session_ends()
    ids = await session.scalars(
        select(Session.id)
        .where(
            Session.status.in_(FREES_THE_HOUR),
            Session.external_calendar_event_id.is_not(None),
            Session.updated_at < untouched_since,
            # Only bounds the scan to `ix_sessions_starts_at`; `ends_at` decides.
            Session.starts_at > now - LONGEST_SESSION,
            ends_at > now,
        )
        .order_by(func.random())
        .limit(limit)
    )
    return list(ids)


async def retry_releases(
    session: AsyncSession,
    *,
    now: dt.datetime,
    calendar: CalendarPort,
    deadline: Deadline,
    untouched_since: dt.datetime,
    dry_run: bool = False,
    limit: int = RELEASE_RETRIES_PER_RUN,
) -> int:
    """Retry the calendar release an ending could not finish (#423).

    `release_meeting` keeps the event id when Google refuses so that a later
    run can try again; this is that run. Each session goes through `on_ended`,
    the one way an ending releases its event (decision 240), and is **committed
    on its own**: a refusal keeps that row's id and the next row still runs.
    Returns how many events were removed, or on a dry run how many would be
    tried, calling nothing.

    **Paced by `deadline`** (`infra.pacing`): no row is started without time to
    finish it, so the retry cannot run its job out.

    **A dead platform grant stops the run**, with one warning: every other row
    would fail the same way, and each would keep its id regardless.

    **Nothing to call, nothing cleared.** `NullCalendar` removes nothing and
    reports success, so clearing ids on it would lose the only handle on events
    a configured calendar could still remove.
    """
    if isinstance(calendar, NullCalendar):
        return 0
    pending = await _unreleased(session, now=now, untouched_since=untouched_since, limit=limit)
    if dry_run:
        return len(pending)
    released = 0
    for session_id in pending:
        if deadline.stops("calendar release retries"):
            break
        outcome = await on_ended(session, session_id, calendar=calendar)
        await session.commit()
        if outcome is ReleaseOutcome.REVOKED:
            logger.warning("platform calendar access revoked; calendar releases paused")
            break
        released += outcome is ReleaseOutcome.RELEASED
    return released
