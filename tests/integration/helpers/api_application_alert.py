"""What `test_api_application_alert.py` shares with other test modules."""

from __future__ import annotations

from uuid import UUID, uuid4

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.application_factories import complete_application

from conftest import add_user, api_token, bearer, grant_admin

APPLY = "/api/v1/users/{user_id}/mentor-profile"


SUBMIT = "/api/v1/me/mentor-application/submit"


async def a_user(engine: AsyncEngine, tag: str, *, role: str = "mentee") -> tuple[UUID, UUID]:
    auth_id = uuid4()
    async with engine.begin() as conn:
        user_id = await add_user(
            conn,
            f"{tag}@example.test",
            auth_id=auth_id,
            first_name="Ada",
            primary_role=role,
            timezone="Africa/Lagos",
        )
    return user_id, auth_id


async def grant(engine: AsyncEngine, user_id: UUID, role: str, *, revoked: bool = False) -> None:
    async with engine.begin() as conn:
        await grant_admin(conn, user_id, role)
        if revoked:
            await conn.execute(
                text(
                    "UPDATE admin_users SET revoked_at = now() "
                    "WHERE user_id = :u AND admin_role = :r"
                ),
                {"u": user_id, "r": role},
            )


async def apply_as(
    client: httpx.AsyncClient, engine: AsyncEngine, user_id: UUID, auth_id: UUID
) -> httpx.Response:
    created = await client.post(
        APPLY.format(user_id=user_id),
        headers=bearer(api_token(auth_id)),
        json={"headline": "I help with applications"},
    )
    assert created.status_code == 201, created.text
    await complete_application(engine, user_id)
    return await client.post(SUBMIT, headers=bearer(api_token(auth_id)))
