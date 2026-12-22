"""What `test_analytics_backfill.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.errors import UpstreamError

T0 = dt.datetime(2026, 5, 1, 9, 0, tzinfo=dt.UTC)


def at(hours: float) -> dt.datetime:
    return T0 + dt.timedelta(hours=hours)


@dataclass
class FakeSink:
    """Takes every batch, or refuses from the ``fail_on``-th call."""

    batches: list[list[dict[str, Any]]] = field(default_factory=list)
    fail_on: int | None = None

    def capture(self, events: list[dict[str, Any]]) -> None:
        if self.fail_on is not None and len(self.batches) + 1 >= self.fail_on:
            raise UpstreamError("analytics capture failed: refused")
        self.batches.append(list(events))

    @property
    def sent(self) -> list[dict[str, Any]]:
        """Every event as it left, person properties (decision 340) and all."""
        return [event for batch in self.batches for event in batch]

    @property
    def events(self) -> list[dict[str, Any]]:
        """Every event without its person's properties: the fact's own event,
        which the tests below compare with the live writer's."""
        return [
            {**e, "properties": {k: v for k, v in e["properties"].items() if k not in PERSON}}
            for e in self.sent
        ]


PERSON = ("$set", "$set_once", "$unset")


async def session_row(
    conn: AsyncConnection,
    mentor: UUID,
    mentee: UUID,
    session_type: UUID,
    status: str,
    *,
    day: int,
    moved_from: UUID | None = None,
) -> UUID:
    return (
        await conn.execute(
            text(
                "INSERT INTO sessions (mentor_id, mentee_id, session_type_id, starts_at, "
                "duration_minutes, status, rescheduled_from_session_id) "
                "VALUES (:m, :e, :t, :s, 45, :st, :r) RETURNING id"
            ),
            {
                "m": mentor,
                "e": mentee,
                "t": session_type,
                "s": T0 + dt.timedelta(days=60 + day),
                "st": status,
                "r": moved_from,
            },
        )
    ).scalar_one()


async def session_event(
    conn: AsyncConnection,
    session_id: UUID,
    from_status: str | None,
    to_status: str,
    when: dt.datetime,
    *,
    actor: UUID | None = None,
    reason_code: str | None = None,
) -> UUID:
    return (
        await conn.execute(
            text(
                "INSERT INTO session_events (session_id, from_status, to_status, actor_id, "
                "actor_type, reason_code, created_at) "
                "VALUES (:s, :f, :t, :a, :at, :r, :w) RETURNING id"
            ),
            {
                "s": session_id,
                "f": from_status,
                "t": to_status,
                "a": actor,
                "at": "user" if actor else "system",
                "r": reason_code,
                "w": when,
            },
        )
    ).scalar_one()


async def status(conn: AsyncConnection, mentor: UUID, status_type: str, when: dt.datetime) -> UUID:
    return (
        await conn.execute(
            text(
                "INSERT INTO mentor_status_events (mentor_user_id, status_type, created_at) "
                "VALUES (:m, :t, :w) RETURNING id"
            ),
            {"m": mentor, "t": status_type, "w": when},
        )
    ).scalar_one()
