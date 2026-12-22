"""What `test_api_me_credits.py` shares with other test modules."""

from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from conftest import (
    add_user,
    api_token,
    bearer,
)


async def seed_mentee(engine: AsyncEngine, auth_id: UUID, *, with_goal: bool = True) -> UUID:
    """A mentee, with a goal unless told otherwise."""
    async with engine.begin() as conn:
        user_id = await add_user(
            conn,
            f"{auth_id}@example.com",
            auth_id=auth_id,
            primary_role="mentee",
            timezone="Africa/Lagos",
        )
        if with_goal:
            await conn.execute(
                text("INSERT INTO mentee_goals (user_id) VALUES (:u)"), {"u": user_id}
            )
        return UUID(str(user_id))


async def credits_of(client: httpx.AsyncClient, auth_id: UUID) -> Any:
    body = (await client.get("/api/v1/me", headers=bearer(api_token(auth_id)))).json()
    return body["credits"]


async def onboard(engine: AsyncEngine, user_id: UUID) -> None:
    """Finished onboarding: credit level 1 (decision 308)."""
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO user_onboarding (user_id, completed_at) VALUES (:u, now())"),
            {"u": user_id},
        )


async def unlock(engine: AsyncEngine, user_id: UUID) -> None:
    """The unlock: credit level 3."""
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO referral_unlocks (user_id, unlocked_by_referral_id) VALUES (:u, NULL)"
            ),
            {"u": user_id},
        )
