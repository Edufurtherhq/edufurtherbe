"""What `test_outbox_emailit_tags.py` shares with other test modules."""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.domain.notifications import Channel


async def tag_rows(engine: AsyncEngine) -> list[dict[str, Any]]:
    async with engine.connect() as conn:
        found = await conn.execute(
            text(
                "SELECT event_type, entity_type, entity_id, destination, payload, status, "
                "attempts, error_detail FROM outbox_events WHERE destination = :d "
                "ORDER BY created_at, id"
            ),
            {"d": Channel.EMAILIT_TAG.value},
        )
        return [dict(row) for row in found.mappings()]
