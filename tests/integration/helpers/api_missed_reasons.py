"""What `test_api_missed_reasons.py` shares with other test modules."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncEngine

from conftest import add_user, api_token, bearer, grant_admin


async def a_stranger(engine: AsyncEngine, tag: str, *, admin: str | None = None) -> Any:
    auth = uuid4()
    async with engine.begin() as conn:
        user = await add_user(conn, f"{tag}@example.test", auth_id=auth)
        if admin is not None:
            await grant_admin(conn, user, "limited_access", revoked=admin == "revoked")
    return user, bearer(api_token(auth))
