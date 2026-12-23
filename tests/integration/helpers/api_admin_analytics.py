"""What `test_api_admin_analytics.py` shares with other test modules."""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.infra.storage.supabase import SupabaseStorage
from conftest import add_user, build_api_app, grant_admin


def app_for(engine: AsyncEngine, storage: SupabaseStorage | None, *, on: bool = True) -> Any:
    return build_api_app(engine, storage, Settings(_env_file=None, admin_analytics_enabled=on))


async def a_user(engine: AsyncEngine, *, email: str | None = None, admin: bool = False) -> UUID:
    async with engine.begin() as conn:
        user = await add_user(
            conn, email or f"{uuid4()}@example.test", primary_role="mentee", timezone="UTC"
        )
        if admin:
            await grant_admin(conn, user)
    return user
