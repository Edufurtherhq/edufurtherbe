"""What `test_api_preview_sessions.py` shares with other test modules."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.helpers.api_admin import make_user

from app.core.config import Settings
from conftest import add_user, api_token, bearer, build_api_app, client_for

BASE = "/api/v1/admin/preview-sessions"


def app_client(engine: AsyncEngine, *, on: bool = True) -> httpx.AsyncClient:
    settings = Settings(_env_file=None, preview_as_user_enabled=on)
    return client_for(build_api_app(engine, None, settings))


@pytest_asyncio.fixture
async def client(db_engine: AsyncEngine) -> AsyncIterator[httpx.AsyncClient]:
    async with app_client(db_engine) as c:
        yield c


class Admin:
    """An admin with a known identity, so a test can mint a second sign-in."""

    def __init__(self, user_id: UUID, auth_id: UUID) -> None:
        self.id = user_id
        self.auth_id = auth_id
        self.sign_in = uuid4()
        self.token = api_token(auth_id, session_id=str(self.sign_in))

    def another_sign_in(self) -> str:
        return api_token(self.auth_id, session_id=str(uuid4()))


async def an_admin(engine: AsyncEngine, role: str = "limited_access") -> Admin:
    auth_id = uuid4()
    user_id = await make_user(engine, auth_id, f"admin-{auth_id}@example.test", role=role)
    return Admin(user_id, auth_id)


async def a_user(
    engine: AsyncEngine, email: str | None = None, *, role: str = "mentor", deleted: bool = False
) -> UUID:
    async with engine.begin() as conn:
        return await add_user(
            conn,
            email or f"user-{uuid4()}@example.test",
            first_name="Grace",
            last_name="Hopper",
            primary_role=role,
            timezone="UTC",
            deleted_at=await conn.scalar(text("SELECT now()")) if deleted else None,
        )


async def start(client: httpx.AsyncClient, admin: Admin, user: UUID) -> dict[str, Any]:
    response = await client.post(BASE, json={"user_id": str(user)}, headers=bearer(admin.token))
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def events(engine: AsyncEngine, preview: str) -> list[dict[str, Any]]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT kind, admin_user_id, target_user_id, path, end_reason "
                "FROM preview_events WHERE session_id = :s ORDER BY created_at, id"
            ),
            {"s": preview},
        )
        return [dict(row) for row in rows.mappings()]


async def age(engine: AsyncEngine, preview: str, **minutes: int) -> None:
    """Move a preview's start and last activity back by these many minutes."""
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE preview_sessions SET "
                "started_at = started_at - make_interval(mins => :s), "
                "last_active_at = last_active_at - make_interval(mins => :a) WHERE id = :p"
            ),
            {"s": minutes.get("started", 0), "a": minutes.get("active", 0), "p": preview},
        )
