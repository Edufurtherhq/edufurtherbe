"""What a session is owed from Daily, Google and QStash once its change is saved,
queued as one outbox row (decisions 401, 402): a confirmed one its room, invite
and reminders, a request its deadline's callbacks, an ended one the removal of
its invite.

The row commits with the change, so a saved one is always followed up and one
that rolled back never is. It is tried as soon as the request has answered,
and then hourly by the settlement until it is done or the session is over.
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Sequence
from typing import Protocol
from uuid import UUID

from sqlalchemy import func, or_, select, true, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.notifications import Channel
from app.infra.db.models.platform import OutboxEvent
from app.infra.db.models.sessions import FREES_THE_HOUR, Session
from app.infra.db.outbox import BATCH, ERROR_CHARS, insert_rows
from app.infra.pacing import NO_DEADLINE, Deadline

__all__ = ["SetUp", "drain_setups", "enqueue_setup", "unfinished_setups"]

logger = logging.getLogger(__name__)

#: The event type of every `Channel.SESSION_SETUP` row.
SESSION_SETUP_EVENT = "session_setup"

#: How long the sweep leaves a setup it has just tried. Under the hour between
#: runs, so one QStash delivers twice does not ask a struggling vendor twice.
RETRY_GAP = dt.timedelta(minutes=50)

#: Tries before an incomplete setup is logged as an error: half a day of them
#: would be too late for a session tomorrow, one is every passing timeout.
TRIES_BEFORE_ERROR = 5

#: What a setup can take when nobody answers: a room, an invite and four
#: reminders, at 15 seconds each. None is started with less time left.
SETUP_SECONDS = 90.0


async def enqueue_setup(session: AsyncSession, session_id: UUID) -> None:
    """Queue what a session is owed now. Does not commit.

    **In place of one still unfinished**, so a session is tried once an hour
    however often it was queued. Replaced, not kept: a drain already working on
    the old one could mark it done without seeing why it was queued again.
    """
    await session.execute(
        update(OutboxEvent)
        .where(
            OutboxEvent.entity_id == session_id,
            OutboxEvent.destination == Channel.SESSION_SETUP,
            OutboxEvent.status == "pending",
        )
        .values(status="skipped", error_detail="queued again")
    )
    await insert_rows(
        session,
        [
            {
                "event_type": SESSION_SETUP_EVENT,
                "entity_type": "session",
                "entity_id": session_id,
                "destination": Channel.SESSION_SETUP,
                "payload": {},
            }
        ],
    )


class SetUp(Protocol):
    """`session_writer.set_up_session` with its adapters: makes what one session
    is owed, committing as it goes. ``False`` when it is over."""

    async def __call__(
        self, session: AsyncSession, session_id: UUID, queued_at: dt.datetime, /
    ) -> bool: ...


async def drain_setups(
    session: AsyncSession,
    *,
    set_up: SetUp,
    entity_id: UUID | None = None,
    ids: Sequence[UUID] | None = None,
    deadline: Deadline = NO_DEADLINE,
) -> dict[str, int]:
    """Set up the queued sessions, the least tried first. Counts by outcome. Narrowed to
    ``entity_id`` or ``ids``, else the hourly sweep's: every one not tried
    within `RETRY_GAP`.

    **Commits, unlike the outbox's drains**: a setup is up to six vendor calls,
    and neither a lock nor a transaction is held while they answer. So two drains
    can take one row, which costs only repeated calls: each is safe to repeat
    (decision 400).

    **Tried until the session is over**, unlike a message: an invite is worth
    having whenever Google comes back. At `TRIES_BEFORE_ERROR` it is logged as an
    error, once, for somebody to look.
    """
    counts = {"sent": 0, "skipped": 0, "failed": 0}
    narrowed = entity_id is not None or ids is not None
    rows = await session.execute(
        select(OutboxEvent.id, OutboxEvent.entity_id, OutboxEvent.created_at, OutboxEvent.attempts)
        .join(Session, Session.id == OutboxEvent.entity_id)
        .where(
            OutboxEvent.status == "pending",
            OutboxEvent.destination == Channel.SESSION_SETUP,
            OutboxEvent.entity_id == entity_id if entity_id is not None else true(),
            OutboxEvent.id.in_(ids) if ids is not None else true(),
            true()
            if narrowed
            else or_(
                OutboxEvent.attempts == 0,
                OutboxEvent.updated_at <= dt.datetime.now(dt.UTC) - RETRY_GAP,
            ),
        )
        # The least tried first, so ones that keep failing never take every run.
        # A move queues both its sessions at one instant: the new one first, since
        # the old one's invite waits for the new one's.
        .order_by(
            OutboxEvent.attempts,
            OutboxEvent.created_at,
            Session.status.in_(FREES_THE_HOUR),
            OutboxEvent.id,
        )
        .limit(BATCH)
    )
    for row in rows.all():
        if deadline.stops("session setups", SETUP_SECONDS):
            break
        extra = {"session_id": str(row.entity_id), "attempts": row.attempts + 1}
        try:
            done = await set_up(session, row.entity_id, row.created_at)
            outcome, why = ("sent", None) if done else ("skipped", "over")
        except Exception as exc:
            await session.rollback()
            outcome, why = "failed", str(exc)[:ERROR_CHARS]
            if row.attempts + 1 == TRIES_BEFORE_ERROR:
                logger.exception("session setup still incomplete", extra=extra)
            else:
                logger.warning("session setup incomplete", extra=extra, exc_info=exc)
        await session.execute(
            update(OutboxEvent)
            # Another drain may have finished it meanwhile: that stands.
            .where(OutboxEvent.id == row.id, OutboxEvent.status == "pending")
            .values(
                status="pending" if outcome == "failed" else outcome,
                attempts=OutboxEvent.attempts + 1,
                error_detail=why,
                sent_at=func.now() if outcome == "sent" else None,
            )
        )
        await session.commit()
        counts[outcome] += 1
    return counts


async def unfinished_setups(
    session: AsyncSession, session_ids: Sequence[UUID]
) -> list[tuple[UUID, str]]:
    """Which of these sessions still have a setup to finish, and what it lacked
    when last tried."""
    rows = await session.execute(
        select(OutboxEvent.entity_id, OutboxEvent.error_detail)
        .where(
            OutboxEvent.entity_id.in_(session_ids),
            OutboxEvent.destination == Channel.SESSION_SETUP,
            OutboxEvent.status == "pending",
        )
        .order_by(OutboxEvent.created_at, OutboxEvent.id)
    )
    return [(row.entity_id, row.error_detail or "not tried") for row in rows]
