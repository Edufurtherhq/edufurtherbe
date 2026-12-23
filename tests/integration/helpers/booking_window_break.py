"""What `test_booking_window_break.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import add_availability, add_session_type, make_public_mentor

#: A Monday, midnight UTC. Every weekday has 09:00-17:00 UTC hours below.
NOW = dt.datetime(2030, 1, 7, tzinfo=dt.UTC)


async def mentor_with_hours(engine: AsyncEngine, tag: str) -> UUID:
    mentor = await make_public_mentor(engine, tag, timezone="UTC")
    for day in range(7):
        await add_availability(
            engine, mentor, day_of_week=day, start="09:00", end="17:00", timezone="UTC"
        )
    return mentor


async def offering(
    engine: AsyncEngine,
    mentor: UUID,
    name: str,
    *,
    window: int | None = None,
    brk: int | None = None,
) -> UUID:
    session_type = await add_session_type(engine, mentor, name=name, duration=60, notice=1440)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE session_type_booking_configs SET booking_window_days = :w, "
                "break_after_minutes = :b WHERE session_type_id = :t"
            ),
            {"w": window, "b": brk, "t": session_type},
        )
    return session_type


async def mentor_defaults(
    engine: AsyncEngine, mentor: UUID, *, window: int | None, brk: int | None
) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE mentor_profiles SET booking_window_days = :w, break_after_minutes = :b "
                "WHERE user_id = :u"
            ),
            {"w": window, "b": brk, "u": mentor},
        )


def at(day: int, hour: int) -> dt.datetime:
    return NOW + dt.timedelta(days=day, hours=hour)
