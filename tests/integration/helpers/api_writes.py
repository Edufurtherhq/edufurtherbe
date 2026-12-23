"""What `test_api_writes.py` shares with other test modules."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from conftest import add_user, grant_admin


async def make_user(engine: AsyncEngine, auth_id: UUID, email: str, *, admin: bool = False) -> UUID:
    async with engine.begin() as conn:
        user_id = await add_user(
            conn,
            email,
            auth_id=auth_id,
            first_name="Ada",
            primary_role="mentee",
            timezone="Africa/Lagos",
        )
        if admin:
            await grant_admin(conn, user_id)
    return user_id


def url(user_id: UUID, suffix: str) -> str:
    return f"/api/v1/users/{user_id}/{suffix}"


async def language_ids(engine: AsyncEngine, *names: str) -> list[UUID]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT id, display_name FROM languages WHERE display_name = ANY(:n)"),
            {"n": list(names)},
        )
        by_name = {row.display_name: row.id for row in rows}
    return [by_name[name] for name in names]
