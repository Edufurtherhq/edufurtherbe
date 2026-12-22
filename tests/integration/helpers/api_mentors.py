"""What `test_api_mentors.py` shares with other test modules."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine


async def give_offering(engine: AsyncEngine, user_id: UUID, slug: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO mentor_service_offerings (mentor_user_id, service_offering_id) "
                "SELECT :u, id FROM service_offerings WHERE slug = :s"
            ),
            {"u": user_id, "s": slug},
        )


async def set_study_country(engine: AsyncEngine, user_id: UUID, code: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE mentor_profiles SET primary_study_country_id = "
                "(SELECT id FROM countries WHERE code = :c) WHERE user_id = :u"
            ),
            {"u": user_id, "c": code},
        )
