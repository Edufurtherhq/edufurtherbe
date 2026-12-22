"""What `test_api_onboarding_completion.py` shares with other test modules."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from conftest import add_user, give_mentee_answers

PATH = "/api/v1/me/onboarding/completion"


async def seed(
    engine: AsyncEngine,
    auth_id: UUID,
    *,
    profile: bool = True,
    goal: bool = True,
    mentor: bool = False,
    answers: bool = True,
) -> UUID:
    async with engine.begin() as conn:
        user_id = await add_user(
            conn,
            f"{auth_id}@example.com",
            auth_id=auth_id,
            primary_role="mentee",
            timezone="Africa/Lagos",
        )
        if profile:
            await conn.execute(
                text("INSERT INTO user_profiles (user_id, about_me) VALUES (:u, 'Hi')"),
                {"u": user_id},
            )
        if goal:
            await conn.execute(
                text("INSERT INTO mentee_goals (user_id) VALUES (:u)"), {"u": user_id}
            )
        if profile and goal and answers:
            await give_mentee_answers(conn, user_id)
        if mentor:
            await conn.execute(
                text("INSERT INTO mentor_profiles (user_id, headline) VALUES (:u, 'Mentor')"),
                {"u": user_id},
            )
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
