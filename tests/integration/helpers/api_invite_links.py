"""What `test_api_invite_links.py` shares with other test modules."""

from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.helpers.api_referrals import (
    CLAIM,
    COMPLETE,
    seed,
)

from conftest import api_token, bearer

LINK = "/api/v1/me/invite-link"


async def create_link(client: httpx.AsyncClient, auth_id: UUID) -> httpx.Response:
    return await client.post(LINK, headers=bearer(api_token(auth_id)))


async def link_code(client: httpx.AsyncClient, auth_id: UUID) -> str:
    return str((await create_link(client, auth_id)).json()["code"])


async def pick(client: httpx.AsyncClient, auth_id: UUID, handle: str) -> httpx.Response:
    return await client.put(LINK, json={"code": handle}, headers=bearer(api_token(auth_id)))


async def claim(client: httpx.AsyncClient, auth_id: UUID, code: str) -> httpx.Response:
    return await client.post(CLAIM, json={"code": code}, headers=bearer(api_token(auth_id)))


async def complete(client: httpx.AsyncClient, auth_id: UUID) -> httpx.Response:
    return await client.post(COMPLETE, headers=bearer(api_token(auth_id)))


async def users(engine: AsyncEngine, n: int, *, complete: bool = True) -> list[UUID]:
    """``n`` signed-up users; returns their auth ids."""
    ids = [uuid4() for _ in range(n)]
    for auth_id in ids:
        await seed(engine, auth_id, complete=complete)
    return ids


async def user_id_of(engine: AsyncEngine, auth_id: UUID) -> UUID:
    async with engine.begin() as conn:
        return UUID(
            str(
                (
                    await conn.execute(
                        text("SELECT id FROM users WHERE auth_id = :a"), {"a": auth_id}
                    )
                ).scalar_one()
            )
        )


async def execute(engine: AsyncEngine, sql: str, **params: Any) -> None:
    async with engine.begin() as conn:
        await conn.execute(text(sql), params)


async def scalar(engine: AsyncEngine, sql: str, **params: Any) -> Any:
    async with engine.begin() as conn:
        return (await conn.execute(text(sql), params)).scalar_one()
