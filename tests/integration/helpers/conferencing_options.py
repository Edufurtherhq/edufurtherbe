"""What `test_conferencing_options.py` shares with other test modules."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine


async def add_option(
    engine: AsyncEngine,
    mentor: UUID,
    *,
    provider: str = "daily",
    is_default: bool = False,
    custom_url: str | None = None,
) -> UUID:
    async with engine.begin() as conn:
        return (
            await conn.execute(
                text(
                    "INSERT INTO mentor_conferencing_options "
                    "(user_id, provider, is_default, custom_url) "
                    "VALUES (:u, :p, :d, :url) RETURNING id"
                ),
                {"u": mentor, "p": provider, "d": is_default, "url": custom_url},
            )
        ).scalar_one()
