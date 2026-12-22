"""What `test_presence_attendance.py` shares with other test modules."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Any

import httpx
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from tests.integration.helpers.api_session_door import attendance_of

from app.infra.clients.daily_presence import Sighting
from app.infra.db.session_writer import observe_presence


async def party(engine: AsyncEngine, session_id: str, role: str) -> dict[str, Any]:
    return next(r for r in await attendance_of(engine, session_id) if r["role"] == role)


async def room_and_users(engine: AsyncEngine, session_id: str) -> dict[str, Any]:
    async with engine.connect() as conn:
        return dict(
            (
                await conn.execute(
                    text(
                        "SELECT external_room_id AS room, mentor_id, mentee_id, starts_at "
                        "FROM sessions WHERE id = :i"
                    ),
                    {"i": session_id},
                )
            )
            .mappings()
            .one()
        )


async def seen(engine: AsyncEngine, sighting: Sighting) -> bool:
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        changed = await observe_presence(session, sighting)
        await session.commit()
    return changed


WEBHOOK = "/api/v1/callbacks/daily"


SECRET = base64.b64encode(b"integration-webhook-secret-32b!").decode()


def with_webhook_secret(api_client: httpx.AsyncClient, secret: str | None) -> None:
    app = api_client._transport.app  # type: ignore[attr-defined]
    app.state.settings = app.state.settings.model_copy(
        update={"daily_webhook_secret": SecretStr(secret) if secret else None}
    )


def delivery(event: dict[str, Any], *, secret: str = SECRET) -> tuple[bytes, dict[str, str]]:
    """A body and the headers Daily would send with it."""
    body = json.dumps(event).encode()
    stamp = "1728432000000"
    digest = hmac.new(base64.b64decode(secret), stamp.encode() + b"." + body, hashlib.sha256)
    return body, {
        "X-Webhook-Timestamp": stamp,
        "X-Webhook-Signature": base64.b64encode(digest.digest()).decode(),
        "Content-Type": "application/json",
    }
