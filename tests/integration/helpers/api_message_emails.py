"""What `test_api_message_emails.py` shares with other test modules."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
from dataclasses import dataclass, field

import httpx
import jwt
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.message_helpers import (
    ROOT,
    Person,
)
from tests.integration.scheduler_fakes import FakeScheduler

from app.domain.messages import MessageContext
from app.domain.notifications import Channel, Notification

PATH = "/api/v1/callbacks/message-emails"


BASE = "https://api.example.test"


APP = "https://app.example.test"


SIGNING_KEY = "not-a-real-signing-key-for-local-tests"


@dataclass
class Recorder:
    """The provider: what would have been sent, and to whom."""

    sent: list[tuple[Notification, str, MessageContext]] = field(default_factory=list)

    def send(
        self,
        *,
        notification: Notification,
        channel: Channel,
        to: str,
        context: MessageContext,
        idempotency_key: str,
    ) -> None:
        del channel, idempotency_key
        self.sent.append((notification, to, context))


@dataclass
class World:
    client: httpx.AsyncClient
    engine: AsyncEngine
    scheduler: FakeScheduler
    notifier: Recorder


@pytest.fixture
def world(db_engine: AsyncEngine, api_client: httpx.AsyncClient) -> World:
    app = api_client._transport.app  # type: ignore[attr-defined]
    scheduler, notifier = FakeScheduler(), Recorder()
    app.state.scheduler = scheduler
    app.state.notifier = notifier
    app.state.settings = app.state.settings.model_copy(
        update={
            "public_base_url": BASE,
            "app_base_url": APP,
            "qstash_current_signing_key": SecretStr(SIGNING_KEY),
        }
    )
    return World(api_client, db_engine, scheduler, notifier)


def signed(body: bytes, *, key: str = SIGNING_KEY, path: str = PATH) -> dict[str, str]:
    """QStash's signature over ``body`` for a delivery to ``path``."""
    now = dt.datetime.now(dt.UTC)
    token = jwt.encode(
        {
            "iss": "Upstash",
            "sub": f"{BASE}{path}",
            "exp": int((now + dt.timedelta(minutes=5)).timestamp()),
            "nbf": int(now.timestamp()),
            "body": base64.urlsafe_b64encode(hashlib.sha256(body).digest()).decode(),
        },
        key,
        algorithm="HS256",
    )
    return {"Upstash-Signature": token, "Content-Type": "application/json"}


async def read_up_to(world: World, reader: Person, other: Person, message_id: str) -> None:
    response = await world.client.post(
        f"{ROOT}/{other.id}/read", json={"up_to": message_id}, headers=reader.headers
    )
    assert response.status_code == 204, response.text
