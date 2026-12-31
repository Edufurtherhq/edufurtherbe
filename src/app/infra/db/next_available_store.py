"""When each bookable mentor is next free — refreshed by a job, read by the card.

ADR 0029 allows this one stored derived value, and only because nothing decides
anything with it: booking reads live slots through `list_slots`, and the card
shows `null` whenever it cannot vouch for what is stored.

WHY THE CARD CAN VOUCH FOR IT
=============================
`trg_log_availability_change` appends a `MentorAvailabilityChange` row whenever
anything that decides a mentor's availability changes. A refresh snapshots the
mentor's change rows *before* it computes, then writes its answer and deletes
exactly those rows. The card vouches only while the mentor has no change rows
left and the slot is still bookable.

Review closed two earlier designs. Comparing the refresh's start time against
a `changed_at` blessed a taken slot when a booking committed after the refresh
read the data, and whenever the app host's clock ran ahead of the database's.
Comparing a `changed_at` for equality fixed both but made every booking lock
the mentor's cache row for its whole transaction. A log has neither problem: a
change the snapshot missed is a row nobody deletes, and appends do not block.

**Two runs can overlap** — a QStash retry after a timeout, or the recovery
script beside the schedule. So a write lands only if it was computed later than
the stored value, and a refused write deletes nothing: the older run's answer
cannot replace a newer one, and cannot clear a change it never saw.

**Each offering's time is kept too** (decision 284), in
`session_type_next_availability`, for the profile's session-type cards. The
mentor's row is the earliest of them (`_earliest`), and they are replaced in
the same transaction only when the mentor's write lands, so that one guard
covers both. Their state is the mentor's rule per offering
(`next_available_state`), with no age of their own.

WHY THE SLOTS ARE `list_slots`
==============================
The card's time is the first instant `list_slots` offers for any of the
mentor's live offerings (an offering's own time: the first it offers for that
one), from `local_date()` through the configured maximum window's last day
(`BookingWindow.max_days`, #221) — the furthest any slot can be offered, with
`list_slots`' instant cutoff dropping what falls past it.
`bookable_until` is that slot's start less the offering's notice: past it
`/slots` no longer offers the slot, so the card stops showing it rather than
promise a time booking refuses.

**The job's calendar reader does not fail open.** `/slots` answers one request
from declared hours when Google is down; stored, that answer would be shown to
everyone for a cycle. So a failed read raises, the mentor is skipped, and
whatever the card showed before stands.

LOCKS, AND WHAT A FAILURE COSTS
===============================
Each mentor is computed, then written and committed on its own, with the clock
read per mentor. Computing takes **no row locks**, so a booking never waits on
a Google call. It does hold the ordinary read locks of an open transaction for
up to one Google timeout, which only DDL would notice — and migrations here set
`lock_timeout` and are retried. One mentor failing is rolled back, logged and
counted; the rest of the run carries on.

**Known limit:** `list_slots` re-reads the mentor's rules and bookings once per
offering, and mentors are computed one after another. At today's few dozen that
is seconds. Bounded concurrency and one load per mentor are the next step if a
run approaches the manifest's timeout.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.availability import BookingWindow, UtcInterval, local_date
from app.infra.db.models.availability import (
    MentorAvailabilityChange,
    MentorNextAvailability,
    SessionTypeNextAvailability,
)
from app.infra.db.models.mentoring import MentorProfile
from app.infra.db.models.user import User
from app.infra.db.next_available_state import unchanged
from app.infra.db.public_visibility import bookable_mentors
from app.infra.db.session_type_store import list_session_types
from app.infra.db.slot_store import FreeBusyReader, list_slots

__all__ = ["refresh_next_available"]

logger = logging.getLogger(__name__)

#: How early a run may arrive and still count a value as due. QStash delivers a
#: few seconds either side of the cron, so a maximum age equal to the interval
#: would otherwise recompute on some runs and skip others. With this, the
#: default of five minutes on a five-minute cron means *every run*.
JITTER = dt.timedelta(seconds=60)


class _OneReadPerMentor:
    """A `FreeBusyReader` that asks the real one once per mentor and range.

    Every offering of one mentor asks for the same range, so without this a
    mentor with three offerings would cost three Google calls a refresh.
    """

    def __init__(self, reader: FreeBusyReader) -> None:
        self.reader = reader
        self.seen: dict[tuple[UUID, dt.datetime, dt.datetime], tuple[UtcInterval, ...]] = {}

    async def busy(
        self, session: AsyncSession, user_id: UUID, start: dt.datetime, end: dt.datetime
    ) -> tuple[UtcInterval, ...]:
        key = (user_id, start, end)
        if key not in self.seen:
            self.seen[key] = await self.reader.busy(session, user_id, start, end)
        return self.seen[key]


@dataclass(frozen=True)
class _Free:
    """One offering's first bookable instant, and until when; both null for none."""

    session_type_id: UUID
    first: dt.datetime | None
    until: dt.datetime | None


async def _free_by_offering(
    session: AsyncSession,
    mentor: UUID,
    *,
    now: dt.datetime,
    reader: FreeBusyReader,
    window: BookingWindow,
) -> list[_Free]:
    """Each live offering's earliest bookable instant, and until when."""
    offerings = await list_session_types(session, mentor, window=window) or []
    zone = (await session.execute(select(User.timezone).where(User.id == mentor))).scalar_one()
    start = local_date(zone, now)
    # Through the window's last, partial day: the cutoff is the instant
    # `now + max_days`, which usually falls mid-day, so ending at that date's
    # start would skip slots that are legally bookable. `list_slots` drops the
    # ones past the instant itself.
    end = start + dt.timedelta(days=window.projection_days)
    once = _OneReadPerMentor(reader)
    found: list[_Free] = []
    for offering in offerings:
        slots = await list_slots(
            session,
            mentor,
            offering["id"],
            start=start,
            end=end,
            now=now,
            window=window,
            external_busy=once,
        )
        first = min((slot.start for slot in slots or ()), default=None)
        until = (
            None
            if first is None
            else first - dt.timedelta(minutes=int(offering["min_notice_minutes"]))
        )
        found.append(_Free(UUID(str(offering["id"])), first, until))
    return found


def _earliest(found: list[_Free]) -> _Free | None:
    """The mentor's value: the earliest offering's, whole, so its time, deadline
    and offering always agree with that offering's own row (decision 284)."""
    best: tuple[dt.datetime, dt.datetime, _Free] | None = None
    for free in found:
        if free.first is None or free.until is None:
            continue
        # The same start from two offerings stays bookable while either takes it.
        if best is None or free.first < best[0] or (free.first == best[0] and free.until > best[1]):
            best = (free.first, free.until, free)
    return best[2] if best is not None else None


async def _save(
    session: AsyncSession,
    mentor: UUID,
    *,
    found: list[_Free],
    computed_at: dt.datetime,
    seen: list[UUID],
) -> bool:
    """Write one mentor's answer unless a later one is already stored.

    Returns whether it was written. **The mentor's row is the one guard**: its
    offerings' rows are written, and rows for offerings no longer live deleted,
    only when it lands, in the same transaction, so they are always from the
    run that wrote it. A refused write deletes no
    change rows: the run that wrote the newer value owns them.
    """
    best = _earliest(found)
    values = {
        "next_available_at": best.first if best else None,
        "bookable_until": best.until if best else None,
        "next_available_session_type_id": best.session_type_id if best else None,
        "computed_at": computed_at,
    }
    written = (
        await session.execute(
            insert(MentorNextAvailability)
            .values(mentor_user_id=mentor, **values)
            .on_conflict_do_update(
                index_elements=["mentor_user_id"],
                set_=values,
                where=MentorNextAvailability.computed_at <= computed_at,
            )
            .returning(MentorNextAvailability.id)
        )
    ).first() is not None
    if not written:
        return False
    await session.execute(
        delete(SessionTypeNextAvailability).where(
            SessionTypeNextAvailability.mentor_user_id == mentor,
            SessionTypeNextAvailability.session_type_id.not_in(
                [free.session_type_id for free in found]
            ),
        )
    )
    if found:
        offering = insert(SessionTypeNextAvailability).values(
            [
                {
                    "mentor_user_id": mentor,
                    "session_type_id": free.session_type_id,
                    "next_available_at": free.first,
                    "bookable_until": free.until,
                }
                for free in found
            ]
        )
        await session.execute(
            offering.on_conflict_do_update(
                index_elements=["mentor_user_id", "session_type_id"],
                set_={
                    "next_available_at": offering.excluded.next_available_at,
                    "bookable_until": offering.excluded.bookable_until,
                },
            )
        )
    if seen:
        await session.execute(
            delete(MentorAvailabilityChange).where(MentorAvailabilityChange.id.in_(seen))
        )
    return True


async def refresh_next_available(
    session: AsyncSession,
    *,
    max_age: dt.timedelta,
    reader: FreeBusyReader,
    window: BookingWindow,
    now: dt.datetime | None = None,
    dry_run: bool = False,
) -> dict[str, int]:
    """Recompute and save every bookable mentor that is due.

    Due is never computed, changed since, or older than `max_age` — age is the
    only thing that catches a change made in Google, which fires no trigger.

    `now` pins the clock for a test. Left out, each mentor reads the database's
    clock as it starts, so a mentor computed late in a long run is not computed
    against the run's start.

    **Commits per mentor.** A dry run computes the same set, writes nothing,
    and its reader records nothing.
    """
    run_clock = now or (await session.execute(select(func.clock_timestamp()))).scalar_one()
    due_query = (
        select(MentorProfile.user_id, MentorNextAvailability.id.is_(None).label("new"))
        .join(User, User.id == MentorProfile.user_id)
        .outerjoin(
            MentorNextAvailability,
            MentorNextAvailability.mentor_user_id == MentorProfile.user_id,
        )
        .where(MentorProfile.user_id.in_(bookable_mentors()))
        .where(
            or_(
                ~unchanged(),
                MentorNextAvailability.computed_at <= run_clock - max_age + JITTER,
            )
        )
    )
    due = (await session.execute(due_query)).all()

    counts = {"created": 0, "refreshed": 0, "open": 0, "failed": 0, "superseded": 0}
    for mentor, new in due:
        try:
            moment = now or (await session.execute(select(func.clock_timestamp()))).scalar_one()
            seen = list(
                (
                    await session.execute(
                        select(MentorAvailabilityChange.id).where(
                            MentorAvailabilityChange.mentor_user_id == mentor
                        )
                    )
                ).scalars()
            )
            found = await _free_by_offering(
                session, mentor, now=moment, reader=reader, window=window
            )
            if dry_run:
                written = True
            else:
                # The run's start, not this mentor's: age is checked against
                # the next run's start, so a mentor reached late in a long run
                # would otherwise be skipped by the next run and refreshed only
                # every other time. It also orders overlapping runs.
                written = await _save(
                    session,
                    mentor,
                    found=found,
                    computed_at=run_clock,
                    seen=seen,
                )
                await session.commit()
        except Exception:
            # One mentor's bad timezone or unreachable calendar must not stop
            # the rest; their card keeps whatever it showed.
            logger.exception("next-available refresh failed for mentor %s", mentor)
            await session.rollback()
            counts["failed"] += 1
            continue
        if not written:
            counts["superseded"] += 1
            continue
        counts["created"] += bool(new)
        counts["refreshed"] += 1
        counts["open"] += _earliest(found) is not None

    if dry_run:
        await session.rollback()
    else:
        # A mentor who stops being bookable is never recomputed, so their log
        # would only grow. Dropping it loses nothing: becoming bookable again
        # is itself a change, and logs one.
        await session.execute(
            delete(MentorAvailabilityChange).where(
                MentorAvailabilityChange.mentor_user_id.not_in(bookable_mentors())
            )
        )
        await session.commit()
    return counts
