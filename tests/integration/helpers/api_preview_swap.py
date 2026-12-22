"""What `test_api_preview_swap.py` shares with other test modules."""

from __future__ import annotations

from uuid import UUID

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.helpers.api_preview_sessions import (
    Admin,
    a_user,
    an_admin,
    start,
)

from app.api.deps.core import PREVIEW_HEADER
from conftest import PROBLEM_JSON, bearer

READ_ONLY = "/problems/read-only-view-as"


def previewing(admin: Admin, preview: str, token: str | None = None) -> dict[str, str]:
    return bearer(token or admin.token) | {PREVIEW_HEADER: preview}


async def live_preview(client: httpx.AsyncClient, engine: AsyncEngine) -> tuple[Admin, UUID, str]:
    admin = await an_admin(engine)
    user = await a_user(engine, role="mentee")
    return admin, user, (await start(client, admin, user))["id"]


async def blocked(engine: AsyncEngine, preview: str) -> list[tuple[str, str]]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT method, endpoint FROM preview_events "
                "WHERE session_id = :s AND kind = 'blocked_write' ORDER BY created_at, id"
            ),
            {"s": preview},
        )
        return [(row.method, row.endpoint) for row in rows]


def assert_read_only(response: httpx.Response) -> None:
    assert response.status_code == 403, response.text
    assert response.headers["content-type"].startswith(PROBLEM_JSON)
    body = response.json()
    assert (body["type"], body["title"], body["code"]) == (
        READ_ONLY,
        "Read only",
        "read_only_view_as",
    )
