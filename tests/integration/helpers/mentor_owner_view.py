"""What `test_mentor_owner_view.py` shares with other test modules."""

from __future__ import annotations

from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import token_for

from conftest import add_user, api_token, bearer


def url(handle: object, tail: str = "") -> str:
    return f"/api/v1/mentors/{handle}{tail}"


async def auth_of(engine: AsyncEngine, user: UUID) -> dict[str, str]:
    return bearer(await token_for(engine, user))


async def a_stranger(engine: AsyncEngine, tag: str) -> dict[str, str]:
    auth_id = uuid4()
    async with engine.begin() as conn:
        await add_user(
            conn,
            f"stranger-{tag}@example.test",
            auth_id=auth_id,
            primary_role="mentee",
            timezone="UTC",
        )
    return bearer(api_token(auth_id))
