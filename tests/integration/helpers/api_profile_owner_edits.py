"""What `test_api_profile_owner_edits.py` shares with other test modules."""

from __future__ import annotations

from uuid import UUID, uuid4

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.helpers.api_writes import make_user

from conftest import api_token, bearer


async def a_user(engine: AsyncEngine, tag: str) -> tuple[UUID, dict[str, str]]:
    auth_id = uuid4()
    user_id = await make_user(engine, auth_id, f"owner-{tag}-{uuid4().hex[:6]}@example.com")
    return user_id, bearer(api_token(auth_id))


async def names_of(engine: AsyncEngine, user_id: UUID) -> tuple[object, object]:
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT first_name, last_name FROM users WHERE id = :u"), {"u": user_id}
            )
        ).one()
    return row[0], row[1]


async def focus_of(engine: AsyncEngine, user_id: UUID) -> tuple[object, object, object] | None:
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT avatar_focus_x, avatar_focus_y, avatar_focus_source "
                    "FROM user_profiles WHERE user_id = :u"
                ),
                {"u": user_id},
            )
        ).first()
    return None if row is None else (row[0], row[1], row[2])


def pointers(response: httpx.Response) -> set[str]:
    return {e["pointer"] for e in response.json()["errors"]}
