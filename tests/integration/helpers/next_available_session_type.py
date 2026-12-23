"""What `test_next_available_session_type.py` shares with other test modules."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import add_availability, add_session_type, make_public_mentor

#: Three days' notice pushes an offering's first slot well past one with none.
LONG_NOTICE = 3 * 24 * 60


async def two_offerings(engine: AsyncEngine, tag: str) -> tuple[UUID, UUID, UUID]:
    """A mentor with a slow offering (added first) and a quick one."""
    mentor = await make_public_mentor(engine, tag, slug=tag)
    # Named so the slow one is listed first (offerings sort by name): the
    # earliest slot must win, not the first offering listed.
    slow = await add_session_type(engine, mentor, name="A slow review", notice=LONG_NOTICE)
    quick = await add_session_type(engine, mentor, name="Z quick chat", notice=0)
    for day in range(7):
        await add_availability(engine, mentor, day_of_week=day)
    return mentor, slow, quick
