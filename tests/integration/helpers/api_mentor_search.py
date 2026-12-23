"""What `test_api_mentor_search.py` shares with other test modules."""

from __future__ import annotations

from uuid import UUID

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

URL = "/api/v1/mentors"


async def give_offering(engine: AsyncEngine, mentor: UUID, slug: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO mentor_service_offerings (mentor_user_id, service_offering_id) "
                "SELECT :u, id FROM service_offerings WHERE slug = :s"
            ),
            {"u": mentor, "s": slug},
        )


async def set_headline(engine: AsyncEngine, mentor: UUID, headline: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE mentor_profiles SET headline = :h WHERE user_id = :u"),
            {"u": mentor, "h": headline},
        )


async def walk(client: httpx.AsyncClient, query: str) -> tuple[int | None, list[str]]:
    """The first page's `total`, and every id across every page."""
    first = (await client.get(f"{URL}?{query}&limit=1")).json()
    total, seen, body = first["total"], [], first
    for _ in range(10):  # bounded: a cursor that never advances fails rather than hangs
        seen.extend(row["id"] for row in body["data"])
        if body["next_cursor"] is None:
            return total, seen
        body = (await client.get(f"{URL}?{query}&limit=1&cursor={body['next_cursor']}")).json()
        assert body["total"] is None, "only the first page is counted"
    raise AssertionError("paging never terminated")
