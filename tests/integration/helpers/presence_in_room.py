"""What `test_presence_in_room.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.helpers.api_meeting_provisioning import a_mentor_on, started
from tests.integration.helpers.presence_attendance import (
    SECRET,
    WEBHOOK,
    delivery,
    room_and_users,
    with_webhook_secret,
)


def joined(room: str, user_id: str, at: dt.datetime, stay: str) -> dict[str, Any]:
    return {
        "type": "participant.joined",
        "id": f"join-{stay}",
        "payload": {
            "room": room,
            "user_id": user_id,
            "joined_at": at.timestamp(),
            "session_id": stay,
        },
    }


def left(
    room: str, user_id: str, at: dt.datetime, stay: str, *, seconds: float = 120.0
) -> dict[str, Any]:
    return {
        "type": "participant.left",
        "id": f"left-{stay}",
        "payload": {
            "room": room,
            "user_id": user_id,
            "joined_at": at.timestamp(),
            "duration": seconds,
            "session_id": stay,
        },
    }


async def send(client: httpx.AsyncClient, event: dict[str, Any]) -> httpx.Response:
    body, headers = delivery(event)
    answered = await client.post(WEBHOOK, content=body, headers=headers)
    assert answered.status_code == 200, answered.text
    return answered


async def a_daily_call(
    client: httpx.AsyncClient, engine: AsyncEngine, tag: str, *, minutes_ago: int = 2
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    with_webhook_secret(client, SECRET)
    setup = await a_mentor_on(engine, tag, "daily")
    session = await started(engine, client, setup, minutes_ago=minutes_ago)
    return setup, session, await room_and_users(engine, session["id"])
