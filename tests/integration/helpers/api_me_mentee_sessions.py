"""What `test_api_me_mentee_sessions.py` shares with other test modules."""

from __future__ import annotations

from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import token_for

from conftest import bearer


async def sign_in(engine: AsyncEngine, user: UUID) -> dict[str, str]:
    """Give an existing user a login, and return the header that uses it.

    The address is replaced too: the factories use `@example.test`, which `/me`
    refuses to serialise as a reserved domain — they were written for public
    reads, where nobody signs in.
    """
    auth_id = uuid4()
    token = await token_for(engine, user, auth_id=auth_id)
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE users SET email = :e WHERE id = :u"),
            {"e": f"{auth_id}@example.com", "u": user},
        )
    return bearer(token)
