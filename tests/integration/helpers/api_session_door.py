"""What `test_api_session_door.py` shares with other test modules."""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine


async def attendance_of(engine: AsyncEngine, session_id: str) -> list[dict[str, Any]]:
    async with engine.connect() as conn:
        result = await conn.execute(
            text(
                "SELECT role, joined_at, attendance_status FROM session_participants "
                "WHERE session_id = :i ORDER BY role"
            ),
            {"i": session_id},
        )
        return [dict(row) for row in result.mappings()]


async def status_of(engine: AsyncEngine, session_id: str) -> str:
    async with engine.connect() as conn:
        return str(
            (
                await conn.execute(
                    text("SELECT status FROM sessions WHERE id = :i"), {"i": session_id}
                )
            ).scalar_one()
        )
