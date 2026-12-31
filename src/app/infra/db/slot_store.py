"""Bookable slots for one mentor's session type, computed on demand.

**Nothing here is stored.** Package D18 settles it: availability is rules and
exceptions, and slots are derived. A stored slot table is the drift that made
the legacy front-search table untrustworthy, and it would be wrong the moment a
session is booked.

**The visibility rule is one statement, and it is the first public one in this
codebase.** Every other read scopes to a viewer; this one has no viewer at all,
so what stands in its place is the mentor's own state:

    approval_status = 'approved' AND listing_status = 'listed'

Both halves are load-bearing and the pair is **not** redundant. `apply_mentor_status`
writes one or the other and never both — that separation is deliberate, so one
event can state one fact — and no CHECK ties them. A `pending` mentor who is
`listed` is therefore a legal row, and gating on listing alone would publish an
unvetted mentor's calendar to anyone who asked.

**Two kinds of busy, subtracted as one.** Sessions this platform booked come
from the database; a connected mentor's other commitments come from Google, read
at the moment of asking and never stored (ADR 0004). By the time `bookable` sees
them they are both just intervals, which is deliberate — a commitment is a
commitment regardless of who knew about it first.

The Google half is **advisory and fails open**: unreachable means it contributed
nothing and the grid is whatever the mentor declared, which is exactly what every
mentor without a connection gets. `sessions_no_mentor_double_booking` remains the
thing that actually prevents a double booking; this only stops one being offered.

**A session's window comes from `session_window()`, not from Python.** The same
function backs `sessions_no_mentor_double_booking`, so the slots this returns
and the constraint that would refuse a booking are computing from one
definition. `starts_at + timedelta(...)` in Python would be a second copy of a
rule the database already owns, and the copy that drifts silently offers a slot
that is taken.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ValidationError
from app.domain.availability import (
    DEFAULT_PROJECTION_DAYS,
    BookingWindow,
    DatedException,
    UtcInterval,
    WeeklyWindow,
    bookable,
    local_date,
    utc_midnight,
)
from app.domain.enums import AvailabilityExceptionType
from app.infra.db.booking_rules import (
    effective_break_minutes,
    effective_duration_minutes,
    effective_min_notice_minutes,
    effective_window_days,
)
from app.infra.db.calendar_store import NullFreeBusy
from app.infra.db.holds import held_slots
from app.infra.db.models.availability import (
    AvailabilityException,
    AvailabilityRule,
    SessionTypeSchedulingWindow,
)
from app.infra.db.models.mentoring import MentorProfile
from app.infra.db.models.sessions import (
    FREES_THE_HOUR,
    Session,
    SessionType,
    SessionTypeBookingConfig,
)
from app.infra.db.models.user import User
from app.infra.db.public_visibility import live_window, mentor_is_public, session_type_is_live

__all__ = [
    "OFFERED_SPAN_DAYS",
    "FreeBusyReader",
    "ReadAhead",
    "list_slots",
    "offered_slot",
    "read_ahead",
]

#: How far either side of a requested instant `offered_slot` asks the grid for.
#:
#: The grid is addressed in the **mentor's** calendar days while a booking names
#: a UTC instant, and the two disagree by up to fourteen hours. One day either
#: side covers every zone, and the extra days cost a handful of rows the
#: membership test discards.
OFFERED_SPAN_DAYS = 1


class FreeBusyReader(Protocol):
    """What `list_slots` needs of a calendar: busy intervals, or nothing.

    **It may end the caller's transaction**, as the real one does before it asks
    Google, so only a caller that has written nothing may pass one that asks.

    Structural rather than inherited, following the room and calendar adapters
    beside it — the null implementation and the real one share no base class and
    do not need one.
    """

    async def busy(
        self, session: AsyncSession, user_id: UUID, start: dt.datetime, end: dt.datetime
    ) -> tuple[UtcInterval, ...]: ...


class ReadAhead:
    """A `FreeBusyReader` that already has its answer (`read_ahead`)."""

    def __init__(self, busy: tuple[UtcInterval, ...] = ()) -> None:
        self.intervals = busy

    async def busy(
        self,
        session: AsyncSession,  # noqa: ARG002 - the port's signature
        user_id: UUID,  # noqa: ARG002
        start: dt.datetime,
        end: dt.datetime,
    ) -> tuple[UtcInterval, ...]:
        return within(self.intervals, start, end)


async def read_ahead(
    session: AsyncSession, reader: FreeBusyReader, user_id: UUID, starts_at: dt.datetime
) -> ReadAhead:
    """The mentor's calendar around ``starts_at``, asked **before** the
    transaction that checks it with `offered_slot` (decision 402): that one
    holds the mentor's hour, and must not hold it while Google answers."""
    return ReadAhead(await reader.busy(session, user_id, *_busy_span(*_offered_days(starts_at))))


def within(
    intervals: tuple[UtcInterval, ...], start: dt.datetime, end: dt.datetime
) -> tuple[UtcInterval, ...]:
    """The intervals that touch ``start``..``end``."""
    return tuple(i for i in intervals if i.start < end and i.end > start)


def _offered_days(starts_at: dt.datetime) -> tuple[dt.date, dt.date]:
    """The days `offered_slot` asks the grid for."""
    day = local_date("UTC", starts_at)
    return (
        day - dt.timedelta(days=OFFERED_SPAN_DAYS),
        day + dt.timedelta(days=OFFERED_SPAN_DAYS + 1),
    )


def _busy_span(start: dt.date, end: dt.date) -> tuple[dt.datetime, dt.datetime]:
    """The instants a grid of these days asks what is busy over. Days are the
    mentor's, so a day wide on each side; `bookable` discards the extra."""
    return utc_midnight(start) - dt.timedelta(days=1), utc_midnight(end) + dt.timedelta(days=1)


#: How far past a full window `next_after_window` looks. Weekly hours recur, so
#: a next time is almost always within a week of the window; four weeks covers
#: a blocked fortnight and keeps the one calendar read below (the longest
#: window plus this) under three months.
LOOK_PAST_WINDOW_DAYS = 28


class _OneRead:
    """A `FreeBusyReader` that reads ``start``..``end`` once and answers every
    narrower question from it: `next_after_window` asks twice, and an anonymous
    caller must cost one budgeted Google call for both (decision 242)."""

    def __init__(self, reader: FreeBusyReader, start: dt.datetime, end: dt.datetime) -> None:
        self.reader, self.start, self.end = reader, start, end
        self.read: tuple[UtcInterval, ...] | None = None

    async def busy(
        self, session: AsyncSession, user_id: UUID, start: dt.datetime, end: dt.datetime
    ) -> tuple[UtcInterval, ...]:
        if start < self.start or end > self.end:
            return await self.reader.busy(session, user_id, start, end)
        if self.read is None:
            self.read = await self.reader.busy(session, user_id, self.start, self.end)
        return within(self.read, start, end)


async def next_after_window(
    session: AsyncSession,
    user_id: UUID,
    session_type_id: UUID,
    *,
    now: dt.datetime,
    window: BookingWindow,
    external_busy: FreeBusyReader | None = None,
    holds_for: UUID | None = None,
) -> tuple[dt.datetime, dt.datetime] | None:
    """When nothing is free inside the offering's window: its first free start
    after the window, and the instant that start becomes bookable (that start
    minus the window). ``None`` when the window has a free time, when nothing
    is free within `LOOK_PAST_WINDOW_DAYS` after it, or when the offering is
    not publicly bookable.

    Owner, 2026-11-21: the booking step says "next time is Sun, Dec 6; you can
    book it from Sun, Nov 22" instead of an empty calendar. **Named, never
    offered**: the window stays a hard limit, and `list_slots` only looks past
    it here. Everything else that makes a time free (notice, breaks, sessions,
    holds, blocks, the mentor's calendar) applies unchanged, because both
    questions are asked of `list_slots` itself.
    """
    offering = (
        (await session.execute(_publicly_bookable(user_id, session_type_id, window)))
        .mappings()
        .first()
    )
    if offering is None:
        return None
    days = int(offering["window_days"])
    today = local_date(offering["timezone"], now)
    own = BookingWindow(max_days=days, default_days=days)
    cutoff = now + dt.timedelta(days=days)
    after_day = local_date(offering["timezone"], cutoff)
    # The span both `list_slots` calls below ask the calendar about, read once.
    once = _OneRead(
        external_busy or NullFreeBusy(),
        utc_midnight(today) - dt.timedelta(days=1),
        utc_midnight(after_day) + dt.timedelta(days=LOOK_PAST_WINDOW_DAYS + 2),
    )

    async def free(start: dt.date, span: int, past: int) -> list[UtcInterval]:
        return (
            await list_slots(
                session,
                user_id,
                session_type_id,
                start=start,
                end=start + dt.timedelta(days=span),
                now=now,
                window=window,
                external_busy=once,
                holds_for=holds_for,
                past_window_days=past,
            )
            or []
        )

    if await free(today, own.projection_days, 0):
        return None
    later = await free(after_day, LOOK_PAST_WINDOW_DAYS + 1, LOOK_PAST_WINDOW_DAYS)
    # The window was just found empty, so every slot here starts past it.
    first = min((slot.start for slot in later), default=None)
    return None if first is None else (first, first - dt.timedelta(days=days))


def _publicly_bookable(user_id: UUID, session_type_id: UUID, window: BookingWindow) -> Select[Any]:
    """The offering, if the public may see it at all.

    Returns nothing — and therefore a 404 — when the mentor is unapproved, is
    unlisted, has no profile, or when the session type belongs to somebody else,
    is inactive, or is soft-deleted. **One response for six reasons**, because
    telling them apart tells anyone who can guess an id which mentors exist and
    what state they are in.

    ``SessionType.mentor_user_id == user_id`` is not decoration: without it a
    caller could read any mentor's session type through any mentor's URL, and
    the duration it returned would be the wrong offering's.
    """
    return (
        select(
            # This offering's length, notice, window and break, resolved
            # (#204, #216): its own, else its mentor's default, else the platform's.
            effective_duration_minutes().label("duration_minutes"),
            effective_min_notice_minutes().label("min_notice_minutes"),
            effective_window_days(window).label("window_days"),
            effective_break_minutes().label("break_minutes"),
            # The mentor's own zone, because `start` and `end` are *their* days.
            # Fetched here rather than in a second statement: a caller who omits
            # `start` needs it to know what "today" means, and this query has
            # already found the mentor.
            User.timezone,
        )
        .select_from(SessionType)
        .join(
            SessionTypeBookingConfig,
            SessionTypeBookingConfig.session_type_id == SessionType.id,
        )
        .join(MentorProfile, MentorProfile.user_id == SessionType.mentor_user_id)
        .join(User, User.id == SessionType.mentor_user_id)
        .where(
            SessionType.id == session_type_id,
            *session_type_is_live(user_id),
            *mentor_is_public(),
        )
    )


def _busy(user_id: UUID, span_start: dt.datetime, span_end: dt.datetime) -> Select[Any]:
    """Every session still occupying the mentor's time over the span.

    **`FREES_THE_HOUR` is subtracted, and the test is whether the session is
    still happening.** A `missed` one cannot arise here at all: its start has
    passed, and `bookable` never offers a slot before `now`.

    **Every status subtracted here is also absent from `LIVE_STATUSES`**, and
    keeping those two in step is the whole job of that constant. The exclusion
    constraint is built over `LIVE_STATUSES`, so a status this query hides but
    the constraint ignores is an hour nobody can book and nothing is protecting
    — hidden from the grid, unguarded in the database, and never coming back.

    That has been a live defect twice. `declined`, `withdrawn` and `expired`
    were the first: a mentee could request every slot, withdraw, and empty a
    mentor's calendar permanently. `cancelled` was the second and survived
    longer, because it looked deliberate — this docstring used to say it "keeps
    its slot until somebody deliberately releases it", and nothing ever
    released it.

    **A mentor who is not free says so with an availability exception**, which
    a cancellation writes when they answer that they are not. It is theirs to
    see and to remove, it applies to every offering, and it is subtracted by
    `bookable` further down rather than here.

    The overlap test is `&&` against `session_window()` rather than a comparison
    on `starts_at`, so a session that began before the span but runs into it is
    caught. Comparing starts alone would miss it, and the slot it occupies would
    be offered.
    """
    window = func.session_window(Session.starts_at, Session.duration_minutes)
    return (
        select(
            func.lower(window).label("start"),
            func.upper(window).label("end"),
            # **Each session's own break**, resolved through the offering it was
            # booked as (#204). Outer joins: a session with no offering, or one
            # whose offering has no config, falls back to the mentor's default.
            effective_break_minutes().label("break_minutes"),
        )
        .select_from(Session)
        .join(MentorProfile, MentorProfile.user_id == Session.mentor_id)
        .outerjoin(
            SessionTypeBookingConfig,
            SessionTypeBookingConfig.session_type_id == Session.session_type_id,
        )
        .where(
            Session.mentor_id == user_id,
            Session.status.notin_(FREES_THE_HOUR),
            window.op("&&")(func.tstzrange(span_start, span_end)),
        )
    )


async def list_slots(
    session: AsyncSession,
    user_id: UUID,
    session_type_id: UUID,
    *,
    start: dt.date | None,
    end: dt.date | None,
    now: dt.datetime,
    window: BookingWindow,
    external_busy: FreeBusyReader | None = None,
    range_cap: int | None = None,
    holds_for: UUID | None = None,
    notice_from: dt.datetime | None = None,
    length_minutes: int | None = None,
    past_window_days: int = 0,
) -> list[UtcInterval] | None:
    """Slots someone could book with this mentor, or ``None`` if they may not look.

    ``None`` means "no such publicly bookable offering" and becomes a 404. An
    **empty list** means the offering exists and has nothing free, which is a
    different and true statement — collapsing the two would tell a caller that a
    fully booked mentor does not exist.

    ``range_cap`` is the widest range a **client** may ask for, and only
    `/slots` passes it. The booking window is a different rule — how far ahead a
    slot may start — and applies to every caller through the cutoff below; the
    internal lookups (booking legality's few-day span, next-available) must not
    be refused by a cap meant for request size, or a small window refuses every
    booking.

    ``now`` is passed in rather than read here. The notice window makes this
    answer depend on the clock, and a function that reads its own clock cannot be
    tested against a DST boundary without moving the machine's timezone.

    **The dates default here rather than at the edge, because the default needs
    the mentor.** An omitted ``start`` means today — and today is a question with
    no answer until a timezone is named. It cannot be the caller's: this endpoint
    takes no token, so there is no profile to read one from, and IP or
    ``Accept-Language`` are guesses that are wrong for anyone travelling. It is
    the **mentor's**, which is also how a supplied ``start`` is already read.

    Using UTC instead would look equivalent and quietly lose slots. A mentor in
    New York at 02:00 UTC is at 21:00 the previous day; their evening window is
    still ahead of them, and a UTC "today" would skip it. Being wrong the other
    way costs nothing, because a day already past yields no slots anyway.

    **A suggested time is held for its mentee** (#339). ``holds_for`` names the
    mentee asking; the time offered to them *at this offering* stays open to
    them, and every other hold counts as busy. ``None`` counts every hold.

    ``notice_from`` moves where the notice window is measured from, and nothing
    else: a time held for a mentee (#339) stays bookable through its hold even
    once the notice floor has passed it, so the floor is measured from when it
    was offered. Nothing earlier than ``now`` is ever offered either way.

    ``past_window_days`` lets the cutoff run that many days past the window, and
    only `next_after_window` passes it: it looks for the first time *after* a
    full window to name, never to offer. Every booking path leaves it at 0, so
    the window stays a hard limit.

    ``length_minutes`` draws the grid at that length instead of the offering's
    current one, and nothing else changes. For a time already offered (#347): it
    was on the grid at its own length when it was offered, so a mentor changing
    the offering's length, which moves every start, does not strand it.
    """
    external_busy = external_busy or NullFreeBusy()
    offering = (
        (await session.execute(_publicly_bookable(user_id, session_type_id, window)))
        .mappings()
        .first()
    )
    if offering is None:
        return None

    if start is None:
        start = local_date(offering["timezone"], now)
    if end is None:
        end = start + dt.timedelta(days=min(DEFAULT_PROJECTION_DAYS, window.projection_days))

    # Validated *after* defaulting, not before. A caller may send `end` alone,
    # and whether that range is legal depends on the `start` we just chose — so
    # checking at the edge would check a value the request did not have.
    if end <= start:
        raise ValidationError("`end` must be after `start`")
    if range_cap is not None and (end - start).days > range_cap:
        raise ValidationError(f"a range may span at most {range_cap} days")

    # **The offering's own windows replace general availability; they do not
    # intersect it.** Asked first, and only if it has none does the mentor's
    # `availability_rules` answer — which is what every offering did before
    # windows existed, and is why an offering with none produces byte-identical
    # slots to before.
    #
    # Intersecting was the obvious reading and the mock's own example shows why
    # it is wrong: deliberate evening and morning windows, intersected with
    # normal working hours, yield zero slots and an empty calendar with nothing
    # to explain it.
    #
    # `exceptions` below are **not** switched. Windows replace *availability*,
    # not *unavailability*: a mentor who blocked a date blocked it for every
    # offering.
    rules = (
        await session.execute(
            select(
                SessionTypeSchedulingWindow.day_of_week,
                SessionTypeSchedulingWindow.start_time,
                SessionTypeSchedulingWindow.end_time,
                SessionTypeSchedulingWindow.timezone,
            ).where(
                SessionTypeSchedulingWindow.session_type_id == session_type_id,
                *live_window(),
            )
        )
    ).mappings()
    windows = [dict(row) for row in rules]

    if not windows:
        windows = [
            dict(row)
            for row in (
                await session.execute(
                    select(
                        AvailabilityRule.day_of_week,
                        AvailabilityRule.start_time,
                        AvailabilityRule.end_time,
                        AvailabilityRule.timezone,
                    ).where(
                        AvailabilityRule.mentor_user_id == user_id,
                        AvailabilityRule.is_active.is_(True),
                        AvailabilityRule.deleted_at.is_(None),
                    )
                )
            ).mappings()
        ]

    exceptions = (
        await session.execute(
            select(
                AvailabilityException.type,
                func.lower(AvailabilityException.date_range).label("start_date"),
                func.upper(AvailabilityException.date_range).label("end_date"),
                AvailabilityException.start_time,
                AvailabilityException.end_time,
                AvailabilityException.timezone,
            ).where(
                AvailabilityException.mentor_user_id == user_id,
                AvailabilityException.deleted_at.is_(None),
            )
        )
    ).mappings()

    span_start, span_end = _busy_span(start, end)
    busy = list((await session.execute(_busy(user_id, span_start, span_end))).mappings())
    # **Held times are busy too**, shaped like booked sessions and carrying
    # their offering's break — a hold is a session that has not been written yet.
    busy += list(
        (
            await session.execute(
                held_slots(
                    user_id,
                    span_start,
                    span_end,
                    now=now,
                    holds_for=holds_for,
                    session_type_id=session_type_id,
                )
            )
        ).mappings()
    )

    # **The mentor's own calendar, subtracted over the same span.** One request
    # for the whole range rather than one per day, and none at all unless this
    # mentor has connected — which most have not.
    #
    # It arrives as intervals because that is all `bookable` accepts and all the
    # scope grants, so the two halves of `busy` are indistinguishable by the
    # time they are subtracted. That is the point: a commitment is a commitment
    # whether we booked it or Google knows about it.
    #
    # **Advisory, and it fails open** (ADR 0004). `external_busy` returns `()`
    # when Google cannot be reached, so an outage degrades this to declared
    # availability alone rather than emptying every connected mentor's calendar.
    # The exclusion constraint remains the thing that actually prevents a double
    # booking; this only stops one being offered.
    elsewhere = await external_busy.busy(session, user_id, span_start, span_end)

    # **The break, both ways** (#204). A booked session occupies its own break
    # after it, whichever offering is asked about next; and a slot of *this*
    # offering needs its own break before the next session, so each session is
    # also pushed earlier by this offering's break. Our sessions only — a
    # Google event is somebody else's commitment, not a session to recover from.
    before = dt.timedelta(minutes=int(offering["break_minutes"]))
    ours = [
        UtcInterval(
            row["start"] - before,
            row["end"] + dt.timedelta(minutes=int(row["break_minutes"])),
        )
        for row in busy
    ]
    # **The window**: nothing starts later than this offering allows ahead of now.
    cutoff = now + dt.timedelta(days=int(offering["window_days"]) + past_window_days)

    return [
        slot
        for slot in bookable(
            rules=[
                WeeklyWindow(
                    day_of_week=row["day_of_week"],
                    start_time=row["start_time"],
                    end_time=row["end_time"],
                    timezone=row["timezone"],
                )
                for row in windows
            ],
            exceptions=[
                DatedException(
                    kind=AvailabilityExceptionType(row["type"]),
                    start_date=row["start_date"],
                    end_date=row["end_date"],
                    timezone=row["timezone"],
                    start_time=row["start_time"],
                    end_time=row["end_time"],
                )
                for row in exceptions
            ],
            busy=ours + list(elsewhere),
            duration_minutes=length_minutes or offering["duration_minutes"],
            min_notice_minutes=offering["min_notice_minutes"],
            now=notice_from or now,
            start=start,
            end=end,
        )
        if slot.start < cutoff and slot.start >= now
    ]


async def offered_slot(
    session: AsyncSession,
    user_id: UUID,
    session_type_id: UUID,
    starts_at: dt.datetime,
    *,
    now: dt.datetime,
    window: BookingWindow,
    external_busy: FreeBusyReader | None = None,
    holds_for: UUID | None = None,
    notice_from: dt.datetime | None = None,
    length_minutes: int | None = None,
) -> UtcInterval | None:
    """The slot the grid offers at exactly ``starts_at``, or ``None``.

    **The one legality check** booking and suggesting both make: a membership
    test against the public grid, asked over a span in the mentor's days so the
    timezone question stays where it is already answered.
    """
    start, end = _offered_days(starts_at)
    slots = await list_slots(
        session,
        user_id,
        session_type_id,
        start=start,
        end=end,
        now=now,
        window=window,
        external_busy=external_busy,
        holds_for=holds_for,
        notice_from=notice_from,
        length_minutes=length_minutes,
    )
    return next((slot for slot in slots or () if slot.start == starts_at), None)
