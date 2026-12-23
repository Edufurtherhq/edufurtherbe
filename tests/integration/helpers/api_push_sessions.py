"""What `test_api_push_sessions.py` shares with other test modules."""

from __future__ import annotations

from uuid import UUID, uuid4

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.helpers.api_push_messages import FakePush, _configure

FCM = "https://fcm.googleapis.com/fcm/send/"


async def browser(engine: AsyncEngine, user: UUID) -> str:
    """A subscribed browser for `user`, written as `push_store.subscribe` would."""
    endpoint = FCM + uuid4().hex
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO push_subscriptions (user_id, endpoint, p256dh, auth) "
                "VALUES (:u, :e, :p, :a)"
            ),
            {"u": user, "e": endpoint, "p": "B" + "p" * 86, "a": "a" * 22},
        )
    return endpoint


def pushed(client: httpx.AsyncClient, *, on: bool = True) -> FakePush:
    app = _configure(client, push=on)
    fake = FakePush()
    app.state.web_push = fake if on else None
    return fake
