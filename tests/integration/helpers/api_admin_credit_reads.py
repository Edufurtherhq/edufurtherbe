"""What `test_api_admin_credit_reads.py` shares with other test modules."""

from __future__ import annotations

from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.helpers.api_admin_credits import a_user

from conftest import api_token, bearer


async def an_admin(engine: AsyncEngine, role: str = "limited_access") -> dict[str, str]:
    auth = uuid4()
    await a_user(engine, auth, role=role)
    return bearer(api_token(auth))
