"""What `test_api_admin_credits.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine

from conftest import add_user, api_token, bearer, grant_admin

CREDITS = "/api/v1/admin/credits"


async def a_user(
    engine: AsyncEngine,
    auth_id: UUID | None = None,
    *,
    role: str | None = None,
    revoked: bool = False,
    deleted: bool = False,
) -> UUID:
    tag = uuid4()
    async with engine.begin() as conn:
        user_id = await add_user(
            conn,
            f"{tag}@example.com",
            auth_id=auth_id,
            first_name="Ada",
            primary_role="mentee",
            timezone="UTC",
            deleted_at=dt.datetime(2026, 1, 1, tzinfo=dt.UTC) if deleted else None,
        )
        if role:
            await grant_admin(conn, user_id, role, revoked=revoked)
    return user_id


async def grant(
    client: httpx.AsyncClient,
    auth_id: UUID,
    user_ids: list[UUID],
    *,
    quantity: int = 2,
    note: str | None = None,
    key: str = "grant-1",
) -> httpx.Response:
    body: dict[str, Any] = {"user_ids": [str(u) for u in user_ids], "quantity": quantity}
    if note is not None:
        body["note"] = note
    return await client.post(
        CREDITS, json=body, headers={**bearer(api_token(auth_id)), "Idempotency-Key": key}
    )
