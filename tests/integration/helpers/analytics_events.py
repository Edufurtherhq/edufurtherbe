"""What `test_analytics_events.py` shares with other test modules."""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.domain.analytics_events import GEOIP_DISABLE


async def events(engine: AsyncEngine, event: str | None = None) -> list[dict[str, Any]]:
    """The analytics payloads queued, oldest first, of one ``event`` or all."""
    async with engine.connect() as conn:
        found = await conn.execute(
            text(
                "SELECT event_type, entity_id, payload FROM outbox_events "
                "WHERE destination = 'analytics' AND (CAST(:e AS text) IS NULL OR event_type = :e) "
                "ORDER BY created_at, id"
            ),
            {"e": event},
        )
        rows = [dict(row) for row in found.mappings()]
    for row in rows:
        # The row and its payload say the same thing.
        assert row["event_type"] == row["payload"]["event"]
        assert str(row["entity_id"]) == row["payload"]["distinct_id"]
        assert row["payload"]["properties"].pop(GEOIP_DISABLE) is True
    return [row["payload"] for row in rows]


def about(payloads: list[dict[str, Any]], session_id: Any) -> list[dict[str, Any]]:
    return [p for p in payloads if p["properties"].get("session_id") == str(session_id)]
