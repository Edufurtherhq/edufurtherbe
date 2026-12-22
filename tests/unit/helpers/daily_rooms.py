"""What `test_daily_rooms.py` shares with other test modules."""

from __future__ import annotations

from typing import Any

import httpx

from app.infra.clients.meetings import DailyRooms


def rooms(handler: Any) -> tuple[DailyRooms, list[httpx.Request]]:
    """An adapter whose calls are captured rather than sent."""
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client = httpx.Client(
        base_url="https://api.daily.co/v1",
        transport=httpx.MockTransport(record),
        headers={"Authorization": "Bearer test-key"},
    )
    return DailyRooms("test-key", client=client), seen
