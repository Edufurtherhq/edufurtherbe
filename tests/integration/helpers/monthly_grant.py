"""What `test_monthly_grant.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.domain.credits import credit_ladder
from app.infra.db.credit_grants import grant_monthly_credits
from app.infra.db.engine import create_session_factory
from conftest import add_qualified_invite, add_user

#: Built from explicit settings, so this suite is about the code rather than
#: about the environment the machine happens to hold.
LADDER = credit_ladder(Settings(_env_file=None))


async def a_user(
    engine: AsyncEngine,
    *,
    role: str = "mentee",
    goal: bool = True,
    unlocked: bool = True,
    deleted: bool = False,
    onboarded: bool = False,
    invited: bool = False,
) -> UUID:
    """A user holding exactly the facts named (decision 308's level reads them)."""
    tag = uuid4()
    async with engine.begin() as conn:
        user_id = await add_user(
            conn,
            f"{tag}@example.com",
            primary_role=role,
            timezone="Africa/Lagos",
            deleted_at=dt.datetime(2026, 1, 1, tzinfo=dt.UTC) if deleted else None,
        )
        if goal:
            await conn.execute(
                text("INSERT INTO mentee_goals (user_id) VALUES (:u)"), {"u": user_id}
            )
        if unlocked:
            await conn.execute(
                text(
                    "INSERT INTO referral_unlocks (user_id, unlocked_by_referral_id) "
                    "VALUES (:u, NULL)"
                ),
                {"u": user_id},
            )
        if onboarded:
            await conn.execute(
                text("INSERT INTO user_onboarding (user_id, completed_at) VALUES (:u, now())"),
                {"u": user_id},
            )
        if invited:
            await add_qualified_invite(conn, user_id)
        return UUID(str(user_id))


async def run_grant(engine: AsyncEngine, *, now: dt.datetime) -> int:
    factory = create_session_factory(engine)
    async with factory() as db:
        granted = await grant_monthly_credits(db, now=now, ladder=LADDER)
        await db.commit()
        return granted
