"""What `test_pause_return_date.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.helpers.mentor_status_log import add_mentor, make_user

from conftest import api_token, bearer

ZONE = "Pacific/Auckland"


async def a_mentor(engine: AsyncEngine, tag: str, zone: str = ZONE) -> tuple[UUID, dict[str, str]]:
    """A paused-capable approved mentor, in `zone`.

    **`zone` exists for the tests that write a timestamp with the database's
    clock and then assert against the process's** — see `midday_zone`. Everything
    else keeps `ZONE`, where the awkward offset is the point.
    """
    auth_id = uuid4()
    mentor = await make_user(engine, auth_id, f"{tag}@example.com")
    await add_mentor(engine, mentor, approved=True)
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE users SET timezone = :z WHERE id = :u"), {"z": zone, "u": mentor}
        )
    return mentor, bearer(api_token(auth_id))


def local_today() -> dt.date:
    return dt.datetime.now(ZoneInfo(ZONE)).date()


def pause_url(mentor: UUID) -> str:
    return f"/api/v1/users/{mentor}/mentor-profile/pause"


async def profile(
    client: httpx.AsyncClient, mentor: UUID, headers: dict[str, str]
) -> dict[str, Any]:
    response = await client.get(f"/api/v1/users/{mentor}/mentor-profile", headers=headers)
    assert response.status_code == 200, response.text
    return dict(response.json())
