"""What `test_mentor_status_log.py` shares with other test modules."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from conftest import add_user, grant_admin

ADMIN = "/api/v1/admin"


#: The smallest pause a mentor can send: a reason is required (decision 390).
PAUSE_BODY = {"reason": "taking_a_break"}


async def make_user(
    engine: AsyncEngine, auth_id: UUID, email: str, *, role: str | None = None
) -> UUID:
    async with engine.begin() as conn:
        user_id = await add_user(
            conn, email, auth_id=auth_id, primary_role="mentee", timezone="UTC"
        )
        if role:
            await grant_admin(conn, user_id, role)
    return user_id


async def add_mentor(engine: AsyncEngine, user_id: UUID, *, approved: bool = False) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO mentor_profiles (user_id, headline) VALUES (:u, 'I help')"),
            {"u": user_id},
        )
        if approved:
            # Through the log, because that is the only write path.
            await conn.execute(
                text(
                    "INSERT INTO mentor_status_events (mentor_user_id, status_type) "
                    "VALUES (:u, 'approved'), (:u, 'listed')"
                ),
                {"u": user_id},
            )
