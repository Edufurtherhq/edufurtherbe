"""What `test_api_me_pending_bookings.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from conftest import add_user

PENDING, CONFIRMED = "pending_mentor_approval", "confirmed"


async def a_user(engine: AsyncEngine, *, goal: bool = False) -> UUID:
    async with engine.begin() as conn:
        user = await add_user(
            conn,
            f"user-{uuid4()}@example.test",
            first_name="Mo",
            primary_role="mentee",
            timezone="UTC",
        )
        if goal:
            await conn.execute(text("INSERT INTO mentee_goals (user_id) VALUES (:u)"), {"u": user})
    return user


async def a_session(
    engine: AsyncEngine,
    mentor: UUID,
    mentee: UUID,
    *,
    days_ahead: int,
    status: str = PENDING,
    respond_in: dt.timedelta = dt.timedelta(days=1),
) -> UUID:
    """A session on `mentor`'s first offering; distinct `days_ahead` keep the
    no-double-booking constraint from meeting two live ones."""
    now = dt.datetime.now(dt.UTC)
    async with engine.begin() as conn:
        return (
            await conn.execute(
                text(
                    "INSERT INTO sessions (mentor_id, mentee_id, session_type_id, starts_at, "
                    " duration_minutes, status, respond_by) "
                    "VALUES (:m, :e, "
                    " (SELECT id FROM session_types WHERE mentor_user_id = :m LIMIT 1), "
                    " :s, 45, :st, :r) RETURNING id"
                ),
                {
                    "m": mentor,
                    "e": mentee,
                    "s": now + dt.timedelta(days=days_ahead),
                    "st": status,
                    "r": now + respond_in if status == PENDING else None,
                },
            )
        ).scalar_one()
