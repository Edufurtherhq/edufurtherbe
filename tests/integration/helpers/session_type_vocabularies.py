"""What `test_session_type_vocabularies.py` shares with other test modules."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine


async def offering_id(engine: AsyncEngine, slug: str) -> str:
    """The catalogue id a `LookupRef` carries, so a form can write it back."""
    async with engine.connect() as conn:
        return str(
            (
                await conn.execute(
                    text("SELECT id FROM service_offerings WHERE slug = :s"), {"s": slug}
                )
            ).scalar_one()
        )
