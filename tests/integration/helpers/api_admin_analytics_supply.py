"""What `test_api_admin_analytics_supply.py` shares with other test modules."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.helpers.api_admin_analytics import a_user


async def account_deleted(engine: AsyncEngine, user: UUID) -> None:
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE users SET deleted_at = now() WHERE id = :u"), {"u": user})


async def profile_deleted(engine: AsyncEngine, mentor: UUID) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE mentor_profiles SET deleted_at = now() WHERE user_id = :u"),
            {"u": mentor},
        )


async def mentee(
    engine: AsyncEngine,
    *,
    countries: tuple[str, ...] = (),
    schools: tuple[UUID | None, ...] = (),
    email: str | None = None,
    admin: bool = False,
    gone: bool = False,
) -> UUID:
    """A mentee with a goal: countries they aim for, schools in order (`None`
    is a school typed that the catalogue does not hold)."""
    user = await a_user(engine, email=email, admin=admin)
    async with engine.begin() as conn:
        goal = (
            await conn.execute(
                text("INSERT INTO mentee_goals (user_id) VALUES (:u) RETURNING id"), {"u": user}
            )
        ).scalar_one()
        for code in countries:
            await conn.execute(
                text(
                    "INSERT INTO mentee_goal_countries (user_id, country_id) "
                    "SELECT :u, id FROM countries WHERE code = :c"
                ),
                {"u": user, "c": code},
            )
        for position, school in enumerate(schools):
            await conn.execute(
                text(
                    "INSERT INTO mentee_goal_schools "
                    "(goal_id, institution_id, school_name_raw, position) "
                    "VALUES (:g, :i, 'Somewhere', :p)"
                ),
                {"g": goal, "i": school, "p": position},
            )
    if gone:
        await account_deleted(engine, user)
    return user
