"""What `test_api_me_origin_country.py` shares with other test modules."""

from __future__ import annotations

from uuid import UUID

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine


async def country(engine: AsyncEngine, code: str) -> tuple[UUID, str]:
    """The catalogue's own id and name for ``code``."""
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT id, display_name FROM countries WHERE code = :c"), {"c": code}
            )
        ).one()
    return row.id, row.display_name


async def me(client: httpx.AsyncClient, headers: dict[str, str]) -> dict[str, object]:
    response = await client.get("/api/v1/me", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()  # type: ignore[no-any-return]
