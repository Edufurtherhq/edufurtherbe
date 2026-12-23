"""What `test_api_admin_analytics_tabs.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import (
    admin_token,
)

from app.core.config import Settings
from app.infra.storage.supabase import SupabaseStorage
from conftest import add_user, build_api_app, client_for, grant_admin

ROOT = "/api/v1/admin/analytics"


async def person(conn: Any, *, admin: bool = False) -> UUID:
    user = await add_user(conn, f"{uuid4()}@example.test", primary_role="mentee", timezone="UTC")
    if admin:
        await grant_admin(conn, user)
    return user


async def session_row(
    conn: Any,
    mentor: UUID,
    mentee: UUID,
    *,
    status: str,
    created: dt.datetime,
    starts: dt.datetime,
    moved_from: UUID | None = None,
) -> UUID:
    return (
        await conn.execute(
            text(
                "INSERT INTO sessions (mentor_id, mentee_id, starts_at, duration_minutes, status, "
                "created_at, rescheduled_from_session_id) "
                "VALUES (:m, :e, :s, 30, :st, :c, :r) RETURNING id"
            ),
            {
                "m": mentor,
                "e": mentee,
                "s": starts,
                "st": status,
                "c": created,
                "r": moved_from,
            },
        )
    ).scalar_one()


async def read(
    engine: AsyncEngine, storage: SupabaseStorage | None, tab: str, **query: str
) -> dict[str, Any]:
    app = build_api_app(engine, storage, Settings(_env_file=None, admin_analytics_enabled=True))
    token = await admin_token(engine)
    async with client_for(app) as client:
        answer: httpx.Response = await client.get(
            f"{ROOT}/{tab}", params=query, headers={"Authorization": f"Bearer {token}"}
        )
    assert answer.status_code == 200, answer.text
    assert answer.headers["Cache-Control"] == "private, no-store"
    return answer.json()
