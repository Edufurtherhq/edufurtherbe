"""What `test_api_referrals.py` shares with other test modules."""

from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from conftest import add_user, api_token, bearer, give_mentee_answers

REFERRALS = "/api/v1/me/referrals"


CLAIM = "/api/v1/me/referrals/claim"


COMPLETE = "/api/v1/me/onboarding/completion"


async def seed(engine: AsyncEngine, auth_id: UUID, *, complete: bool = True) -> UUID:
    """A user who can finish onboarding, unless told otherwise."""
    async with engine.begin() as conn:
        user_id = await add_user(
            conn,
            f"{auth_id}@example.com",
            auth_id=auth_id,
            primary_role="mentee",
            timezone="Africa/Lagos",
        )
        if complete:
            await conn.execute(
                text("INSERT INTO user_profiles (user_id, about_me) VALUES (:u, 'Hi')"),
                {"u": user_id},
            )
            await conn.execute(
                text("INSERT INTO mentee_goals (user_id) VALUES (:u)"), {"u": user_id}
            )
            await give_mentee_answers(conn, user_id)
        return UUID(str(user_id))


async def balance_of(engine: AsyncEngine, user_id: UUID) -> int:
    async with engine.begin() as conn:
        return int(
            (
                await conn.execute(
                    text(
                        "SELECT COALESCE(SUM(quantity_remaining), 0) "
                        "FROM credit_lots WHERE user_id = :u"
                    ),
                    {"u": user_id},
                )
            ).scalar_one()
        )


async def unlocks_of(engine: AsyncEngine, user_id: UUID) -> int:
    async with engine.begin() as conn:
        return int(
            (
                await conn.execute(
                    text("SELECT count(*) FROM referral_unlocks WHERE user_id = :u"),
                    {"u": user_id},
                )
            ).scalar_one()
        )


async def invite(client: httpx.AsyncClient, auth_id: UUID, email: str | None = None) -> Any:
    body = {"invitee_email": email} if email else {}
    return await client.post(REFERRALS, json=body, headers=bearer(api_token(auth_id)))
