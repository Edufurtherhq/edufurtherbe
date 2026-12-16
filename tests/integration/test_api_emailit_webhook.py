"""Emailit's webhook: one unsubscribe stops all marketing (decision 381)."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.emailit_fakes import FakeAudiences

from app.core.config import Settings
from conftest import build_api_app, client_for

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

URL = "/api/v1/callbacks/emailit"
SECRET = "whsec_" + "ab" * 32


def event(kind: str, email: str) -> dict[str, Any]:
    return {
        "event_id": "evt_1",
        "type": kind,
        "object": "event",
        "data": {"object": {"contact": {"id": "con_1", "email": email}}},
    }


def signed(body: bytes, *, secret: str = SECRET, stamp: int | None = None) -> dict[str, str]:
    at = str(int(time.time()) if stamp is None else stamp)
    digest = hmac.new(secret.encode(), f"{at}.".encode() + body, hashlib.sha256).hexdigest()
    return {
        "X-Emailit-Signature": digest,
        "X-Emailit-Timestamp": at,
        "Content-Type": "application/json",
    }


@pytest_asyncio.fixture
async def wired(db_engine: AsyncEngine) -> AsyncIterator[tuple[httpx.AsyncClient, FakeAudiences]]:
    settings = Settings(_env_file=None, emailit_webhook_secret=SecretStr(SECRET))
    app = build_api_app(db_engine, None, settings)
    audiences = FakeAudiences()
    app.state.audiences = audiences
    async with client_for(app) as client:
        yield client, audiences


async def test_an_unsubscribe_turns_marketing_off(
    wired: tuple[httpx.AsyncClient, FakeAudiences],
) -> None:
    client, audiences = wired
    body = json.dumps(
        [
            event("email.delivered", "obi@example.test"),
            event("email.unsubscribed", "Ada@Example.test"),
        ]
    ).encode()

    response = await client.post(URL, content=body, headers=signed(body))

    assert response.status_code == 200, response.text
    assert response.json() == {"applied": 1}
    assert audiences.stopped == ["ada@example.test"]


async def test_a_resubscribe_never_turns_marketing_back_on(
    wired: tuple[httpx.AsyncClient, FakeAudiences],
) -> None:
    client, audiences = wired
    body = json.dumps(
        [
            event("email.unsubscribed", "ada@example.test"),
            event("email.resubscribed", "ada@example.test"),
            event("email.resubscribed", "obi@example.test"),
        ]
    ).encode()

    response = await client.post(URL, content=body, headers=signed(body))

    assert response.status_code == 200, response.text
    assert audiences.calls == ["stop_marketing"]
    assert audiences.stopped == ["ada@example.test"]


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"secret": "whsec_" + "cd" * 32},
        {"stamp": int(time.time()) - 301},
    ],
    ids=["unsigned", "wrong-secret", "stale"],
)
async def test_an_unproven_delivery_changes_nothing(
    wired: tuple[httpx.AsyncClient, FakeAudiences], headers: dict[str, Any]
) -> None:
    client, audiences = wired
    body = json.dumps([event("email.unsubscribed", "ada@example.test")]).encode()
    sent = signed(body, **headers) if headers else {"Content-Type": "application/json"}

    response = await client.post(URL, content=body, headers=sent)

    assert response.status_code == 401, response.text
    assert audiences.calls == []


async def test_a_body_changed_after_signing_changes_nothing(
    wired: tuple[httpx.AsyncClient, FakeAudiences],
) -> None:
    client, audiences = wired
    body = json.dumps([event("email.resubscribed", "ada@example.test")]).encode()
    forged = body.replace(b"resubscribed", b"unsubscribed")

    response = await client.post(URL, content=forged, headers=signed(body))

    assert response.status_code == 401
    assert audiences.calls == []


async def test_with_no_secret_every_delivery_is_refused(db_engine: AsyncEngine) -> None:
    app = build_api_app(db_engine, None, Settings(_env_file=None))
    audiences = FakeAudiences()
    app.state.audiences = audiences
    body = json.dumps([event("email.unsubscribed", "ada@example.test")]).encode()
    async with client_for(app) as client:
        response = await client.post(URL, content=body, headers=signed(body))

    assert response.status_code == 401
    assert audiences.calls == []


async def test_a_failure_at_emailit_is_retried_by_emailit(db_engine: AsyncEngine) -> None:
    """502, so Emailit redelivers the batch; setting a status again is harmless."""
    settings = Settings(_env_file=None, emailit_webhook_secret=SecretStr(SECRET))
    app = build_api_app(db_engine, None, settings)
    app.state.audiences = FakeAudiences(fail_all=True)
    body = json.dumps([event("email.unsubscribed", "ada@example.test")]).encode()
    async with client_for(app) as client:
        response = await client.post(URL, content=body, headers=signed(body))

    assert response.status_code == 502


async def test_a_verified_body_that_is_not_json_is_acknowledged(
    wired: tuple[httpx.AsyncClient, FakeAudiences],
) -> None:
    """Retrying cannot make it readable, so it is not refused."""
    client, audiences = wired
    body = b"not json"

    response = await client.post(URL, content=body, headers=signed(body))

    assert response.status_code == 200
    assert response.json() == {"applied": 0}
    assert audiences.calls == []


async def test_an_unsubscribe_it_cannot_read_is_logged_without_an_address(
    wired: tuple[httpx.AsyncClient, FakeAudiences], caplog: pytest.LogCaptureFixture
) -> None:
    client, audiences = wired
    caplog.set_level(logging.WARNING, logger="app.api.deps.emailit_webhooks")
    body = json.dumps(
        [{"type": "email.unsubscribed", "data": {"object": {"contact": None, "to": "x"}}}]
    ).encode()

    response = await client.post(URL, content=body, headers=signed(body))

    assert response.status_code == 200
    assert audiences.calls == []
    [warning] = [r for r in caplog.records if r.getMessage() == "emailit unsubscribes unreadable"]
    assert warning.unreadable == 1  # type: ignore[attr-defined]


async def test_an_address_emailit_lacks_is_acknowledged_and_the_rest_applied(
    db_engine: AsyncEngine,
) -> None:
    settings = Settings(_env_file=None, emailit_webhook_secret=SecretStr(SECRET))
    app = build_api_app(db_engine, None, settings)
    app.state.audiences = audiences = FakeAudiences(missing=["gone@example.test"])
    body = json.dumps(
        [
            event("email.unsubscribed", "gone@example.test"),
            event("email.unsubscribed", "ada@example.test"),
        ]
    ).encode()
    async with client_for(app) as client:
        response = await client.post(URL, content=body, headers=signed(body))

    assert response.status_code == 200
    assert response.json() == {"applied": 1}
    assert audiences.stopped == ["ada@example.test"]
