"""What `test_api_mentors_personalised.py` shares with other test modules."""

from __future__ import annotations

from uuid import UUID, uuid4

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import make_bookable_mentor
from tests.integration.helpers.api_mentor_search import give_offering

from conftest import add_user, api_token, bearer

URL = "/api/v1/mentors"


INTERVIEW = "interview-preparation"


async def a_mentee(
    engine: AsyncEngine, tag: str, goals: tuple[str, ...] = ()
) -> tuple[UUID, dict[str, str]]:
    """A signed-in mentee, with each slug in `goals` as a goal need."""
    auth_id = uuid4()
    async with engine.begin() as conn:
        user = await add_user(
            conn,
            f"mentee-{tag}@example.com",
            auth_id=auth_id,
            primary_role="mentee",
            timezone="UTC",
        )
        if goals:
            await conn.execute(text("INSERT INTO mentee_goals (user_id) VALUES (:u)"), {"u": user})
            for slug in goals:
                await conn.execute(
                    text(
                        "INSERT INTO mentee_goal_needs (user_id, service_offering_id) "
                        "SELECT :u, id FROM service_offerings WHERE slug = :s"
                    ),
                    {"u": user, "s": slug},
                )
    return user, bearer(api_token(auth_id))


async def a_mentor(engine: AsyncEngine, tag: str, *offerings: str) -> UUID:
    mentor = await make_bookable_mentor(engine, tag)
    for slug in offerings:
        await give_offering(engine, mentor, slug)
    return mentor


async def listed(
    client: httpx.AsyncClient, headers: dict[str, str] | None = None, query: str = ""
) -> list[str]:
    """Every mentor id across every page, in order."""
    ids: list[str] = []
    cursor: str | None = None
    while True:
        page_query = f"?limit=2{query}" + (f"&cursor={cursor}" if cursor else "")
        body = (await client.get(URL + page_query, headers=headers or {})).json()
        ids += [row["id"] for row in body["data"]]
        cursor = body["next_cursor"]
        if cursor is None:
            return ids
