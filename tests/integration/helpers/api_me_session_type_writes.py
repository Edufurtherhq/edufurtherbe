"""What `test_api_me_session_type_writes.py` shares with other test modules."""

from __future__ import annotations

from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import make_public_mentor, token_for

from conftest import add_user

URL = "/api/v1/me/session-types"


async def as_mentor(engine: AsyncEngine, tag: str) -> tuple[UUID, UUID]:
    mentor = await make_public_mentor(engine, tag)
    auth_id = uuid4()
    await token_for(engine, mentor, auth_id=auth_id)
    return mentor, auth_id


async def as_mentee(engine: AsyncEngine, tag: str) -> UUID:
    """A user with no mentor profile — the caller a write has no true empty
    answer for."""
    auth_id = uuid4()
    async with engine.begin() as conn:
        await add_user(
            conn,
            f"mentee-{tag}-{uuid4()}@example.test",
            auth_id=auth_id,
            first_name="Mo",
            primary_role="mentee",
            timezone="UTC",
        )
    return auth_id


def body(**overrides: object) -> dict[str, object]:
    return {"name": "SOP review", "duration_minutes": 45} | overrides
