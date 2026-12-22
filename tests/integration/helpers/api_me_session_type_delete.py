"""What `test_api_me_session_type_delete.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import make_public_mentor, token_for

from conftest import add_user

URL = "/api/v1/me/session-types"


async def as_mentor(engine: AsyncEngine, tag: str) -> tuple[UUID, UUID]:
    mentor = await make_public_mentor(engine, tag)
    auth_id = uuid4()
    await token_for(engine, mentor, auth_id=auth_id)
    return mentor, auth_id


async def book(
    engine: AsyncEngine, mentor: UUID, session_type: UUID, *, status: str, days: int = 1
) -> None:
    """One session on a **named** offering.

    `factories.add_completed_sessions` picks the mentor's first session type with
    `LIMIT 1`, which cannot express "this offering and not that one" — and that
    distinction is what half this file tests.
    """
    async with engine.begin() as conn:
        mentee = await add_user(
            conn,
            f"mentee-{uuid4()}@example.test",
            first_name="Mentee",
            primary_role="mentee",
            timezone="Africa/Lagos",
        )
        await conn.execute(
            text(
                "INSERT INTO sessions "
                "(mentor_id, mentee_id, session_type_id, starts_at, duration_minutes, status) "
                "VALUES (:m, :e, :t, :starts, 45, :status)"
            ),
            {
                "m": mentor,
                "e": mentee,
                "t": session_type,
                "starts": dt.datetime.now(dt.UTC) + dt.timedelta(days=days),
                "status": status,
            },
        )
