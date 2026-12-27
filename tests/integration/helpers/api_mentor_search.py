"""What `test_api_mentor_search.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
from uuid import UUID

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

URL = "/api/v1/mentors"
TESTS = "test-preparation"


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


async def store_next_free(
    engine: AsyncEngine,
    mentor: UUID,
    at: dt.datetime | None,
    *,
    until: dt.datetime | None = None,
    changed_since: bool = False,
) -> None:
    """Write the refresh job's answer for `mentor`: free at `at` (`None` for
    nothing free), bookable until `until` (an hour before `at` by default).

    The change log is cleared as a refresh would, unless `changed_since`, which
    leaves one row behind: something changed after the refresh looked.
    """
    if until is None and at is not None:
        until = at - dt.timedelta(hours=1)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO mentor_next_availability "
                "(mentor_user_id, next_available_at, bookable_until, computed_at) "
                "VALUES (:u, :at, :until, now())"
            ),
            {"u": mentor, "at": at, "until": until},
        )
        await conn.execute(
            text("DELETE FROM mentor_availability_changes WHERE mentor_user_id = :u"),
            {"u": mentor},
        )
        if changed_since:
            await conn.execute(
                text("INSERT INTO mentor_availability_changes (mentor_user_id) VALUES (:u)"),
                {"u": mentor},
            )


def soon(days: float) -> dt.datetime:
    return (dt.datetime.now(dt.UTC) + dt.timedelta(days=days)).replace(microsecond=0)


async def walk(client: httpx.AsyncClient, query: str) -> set[str]:
    """Every id across every page: each once, and as many as page one's `total`."""
    first = (await client.get(f"{URL}?{query}&limit=1")).json()
    seen: list[str] = []
    body = first
    for _ in range(10):  # bounded: a cursor that never advances fails rather than hangs
        seen.extend(row["id"] for row in body["data"])
        if body["next_cursor"] is None:
            assert first["total"] == len(seen) == len(set(seen))
            return set(seen)
        body = (await client.get(f"{URL}?{query}&limit=1&cursor={body['next_cursor']}")).json()
        assert body["total"] is None, "only the first page is counted"
    raise AssertionError("paging never terminated")
