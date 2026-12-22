"""What `test_api_me_intake.py` shares with other test modules."""

from __future__ import annotations

from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import make_public_mentor, token_for


def url(session_type: UUID) -> str:
    return f"/api/v1/me/session-types/{session_type}/questions"


async def as_mentor(engine: AsyncEngine, tag: str) -> tuple[UUID, UUID]:
    mentor = await make_public_mentor(engine, tag)
    auth_id = uuid4()
    await token_for(engine, mentor, auth_id=auth_id)
    return mentor, auth_id
