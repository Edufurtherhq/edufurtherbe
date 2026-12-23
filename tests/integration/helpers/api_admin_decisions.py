"""What `test_api_admin_decisions.py` shares with other test modules."""

from __future__ import annotations

from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.helpers.api_admin import make_user

from conftest import api_token


async def deciding_admin(engine: AsyncEngine) -> tuple[str, UUID]:
    auth_id = uuid4()
    admin = await make_user(engine, auth_id, f"d-{auth_id}@example.test", role="mentor_approval")
    return api_token(auth_id), admin
