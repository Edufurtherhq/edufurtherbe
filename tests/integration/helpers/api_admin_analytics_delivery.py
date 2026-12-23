"""What `test_api_admin_analytics_delivery.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text

from conftest import add_user

ROOT = "/api/v1/admin/analytics"


def at(day: int, hour: int = 9, month: int = 11, year: int = 2026) -> dt.datetime:
    return dt.datetime(year, month, day, hour, tzinfo=dt.UTC)


async def person(conn: Any) -> UUID:
    return await add_user(conn, f"{uuid4()}@example.test", primary_role="mentee", timezone="UTC")


async def booked(
    conn: Any,
    mentor: UUID,
    mentee: UUID,
    status: str,
    starts: dt.datetime,
    *,
    mentor_row: str | None = None,
    mentee_row: str | None = None,
    cancelled: tuple[str, UUID | None, dt.datetime] | None = None,
) -> UUID:
    session = (
        await conn.execute(
            text(
                "INSERT INTO sessions (mentor_id, mentee_id, starts_at, duration_minutes, "
                "status, created_at) VALUES (:m, :e, :s, 30, :st, :c) RETURNING id"
            ),
            {
                "m": mentor,
                "e": mentee,
                "s": starts,
                "st": status,
                "c": starts - dt.timedelta(days=3),
            },
        )
    ).scalar_one()
    for user, role, row in ((mentor, "mentor", mentor_row), (mentee, "mentee", mentee_row)):
        if row is not None:
            await conn.execute(
                text(
                    "INSERT INTO session_participants (session_id, user_id, role, "
                    "attendance_status) VALUES (:s, :u, :r, :a)"
                ),
                {"s": session, "u": user, "r": role, "a": row},
            )
    if cancelled is not None:
        actor_type, actor, when = cancelled
        await conn.execute(
            text(
                "INSERT INTO session_events (session_id, from_status, to_status, actor_type, "
                "actor_id, created_at) VALUES (:s, 'confirmed', 'cancelled', :t, :a, :at)"
            ),
            {"s": session, "t": actor_type, "a": actor, "at": when},
        )
    return session
