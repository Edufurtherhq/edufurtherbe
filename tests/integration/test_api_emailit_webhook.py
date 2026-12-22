"""Emailit's webhook: one unsubscribe stops all marketing (decision 381); a
resubscribe the person made turns it back on, if it is the latest (382)."""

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
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.emailit_fakes import FakeAudiences

from app.core.config import Settings
from conftest import build_api_app, client_for

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

URL = "/api/v1/callbacks/emailit"
SECRET = "whsec_" + "ab" * 32


T1, T2, T3 = "2026-12-16T10:00:00.000Z", "2026-12-16T11:00:00.000Z", "2026-12-16T12:00:00.000Z"
OFF, ON = "email.unsubscribed", "email.resubscribed"


def event(kind: str, email: str, at: str | None = None) -> dict[str, Any]:
    """An Emailit event; ``at`` goes in the field its kind carries its time in."""
    obj: dict[str, Any] = {"contact": {"id": "con_1", "email": email}}
    if at is not None:
        obj["resubscribed_at" if kind == ON else "unsubscribed_at"] = at
    return {"event_id": "evt_1", "type": kind, "object": "event", "data": {"object": obj}}


def batch(*events: dict[str, Any]) -> bytes:
    return json.dumps(list(events)).encode()


async def held(engine: AsyncEngine) -> list[tuple[str, str]]:
    """Every recorded choice, as (choice, chosen_at in UTC)."""
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT choice, to_char(chosen_at AT TIME ZONE 'UTC', 'HH24:MI') "
                "FROM marketing_choices ORDER BY chosen_at"
            )
        )
    return [(r[0], r[1]) for r in rows]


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


async def test_a_later_resubscribe_turns_marketing_back_on(
    wired: tuple[httpx.AsyncClient, FakeAudiences], db_engine: AsyncEngine
) -> None:
    client, audiences = wired
    body = batch(event(OFF, "ada@example.test", T1), event(ON, "Ada@Example.test", T2))

    response = await client.post(URL, content=body, headers=signed(body))

    assert response.status_code == 200, response.text
    assert response.json() == {"applied": 2}
    assert audiences.calls == ["stop_marketing", "resume_marketing"]
    assert audiences.resumed == ["ada@example.test"]
    assert await held(db_engine) == [("resubscribed", "11:00")]


async def test_an_older_choice_delivered_late_changes_nothing(
    wired: tuple[httpx.AsyncClient, FakeAudiences], db_engine: AsyncEngine
) -> None:
    """Emailit's retry of an older delivery lands after a newer one."""
    client, audiences = wired
    newer = batch(event(ON, "ada@example.test", T2))
    older = batch(event(OFF, "ada@example.test", T1))
    await client.post(URL, content=newer, headers=signed(newer))

    response = await client.post(URL, content=older, headers=signed(older))

    assert response.status_code == 200
    assert response.json() == {"applied": 0}
    assert audiences.calls == ["resume_marketing"]
    assert await held(db_engine) == [("resubscribed", "11:00")]


async def test_a_replayed_delivery_is_applied_once(
    wired: tuple[httpx.AsyncClient, FakeAudiences],
) -> None:
    client, audiences = wired
    body = batch(event(ON, "ada@example.test", T2))
    await client.post(URL, content=body, headers=signed(body))

    response = await client.post(URL, content=body, headers=signed(body))

    assert response.json() == {"applied": 0}
    assert audiences.resumed == ["ada@example.test"]


async def test_a_later_unsubscribe_wins_over_a_resubscribe(
    wired: tuple[httpx.AsyncClient, FakeAudiences], db_engine: AsyncEngine
) -> None:
    client, audiences = wired
    first = batch(event(ON, "ada@example.test", T1))
    then = batch(event(OFF, "ada@example.test", T3))
    await client.post(URL, content=first, headers=signed(first))

    response = await client.post(URL, content=then, headers=signed(then))

    assert response.json() == {"applied": 1}
    assert audiences.calls == ["resume_marketing", "stop_marketing"]
    assert await held(db_engine) == [("unsubscribed", "12:00")]


async def test_a_resubscribe_with_no_time_is_never_applied(
    wired: tuple[httpx.AsyncClient, FakeAudiences], db_engine: AsyncEngine
) -> None:
    """It cannot be ordered against the unsubscribe it would undo."""
    client, audiences = wired
    body = batch(event(ON, "ada@example.test"), event(ON, "obi@example.test", "not a time"))

    response = await client.post(URL, content=body, headers=signed(body))

    assert response.json() == {"applied": 0}
    assert audiences.calls == []
    assert await held(db_engine) == []


async def test_an_unsubscribe_with_no_time_is_taken_as_made_on_arrival(
    wired: tuple[httpx.AsyncClient, FakeAudiences], db_engine: AsyncEngine
) -> None:
    """Stopping is the safe side: a resubscribe made before it arrived, retried
    afterwards, does not undo it."""
    client, audiences = wired
    untimed = batch(event(OFF, "ada@example.test"))
    retried = batch(event(ON, "ada@example.test", T2))

    first = await client.post(URL, content=untimed, headers=signed(untimed))
    second = await client.post(URL, content=retried, headers=signed(retried))

    assert first.json() == {"applied": 1}
    assert second.json() == {"applied": 0}
    assert audiences.calls == ["stop_marketing"]
    assert [choice for choice, _ in await held(db_engine)] == ["unsubscribed"]


async def test_a_time_ahead_of_ours_cannot_outrank_a_later_unsubscribe(
    wired: tuple[httpx.AsyncClient, FakeAudiences], db_engine: AsyncEngine
) -> None:
    """Each time is capped at its arrival, so the later arrival wins."""
    client, audiences = wired
    ahead = batch(event(ON, "ada@example.test", "2099-01-02T00:00:00Z"))
    then = batch(event(OFF, "ada@example.test", "2099-01-01T00:00:00Z"))

    await client.post(URL, content=ahead, headers=signed(ahead))
    response = await client.post(URL, content=then, headers=signed(then))

    assert response.json() == {"applied": 1}
    assert audiences.calls == ["resume_marketing", "stop_marketing"]
    assert [choice for choice, _ in await held(db_engine)] == ["unsubscribed"]


async def test_the_table_holds_only_a_hash_of_the_address(
    wired: tuple[httpx.AsyncClient, FakeAudiences], db_engine: AsyncEngine
) -> None:
    client, _ = wired
    body = batch(event(OFF, " Ada@Example.test ", T1))
    await client.post(URL, content=body, headers=signed(body))

    async with db_engine.connect() as conn:
        row = (await conn.execute(text("SELECT to_jsonb(m)::text FROM marketing_choices m"))).one()
        stored = (await conn.execute(text("SELECT address_hash FROM marketing_choices"))).one()
    # The address, or any piece of it a column could carry; "ada" alone also
    # turns up in the row's random hex ids, so it is not a test of the address.
    assert not any(part in row[0].lower() for part in ("ada@", "example.test"))
    assert bytes(stored[0]) == hashlib.sha256(b"ada@example.test").digest()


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


async def test_the_retry_after_a_failure_applies_the_choice(db_engine: AsyncEngine) -> None:
    """The failed choice is not recorded, so the retry still finds it news;
    the choice before it was applied and is not sent twice."""
    settings = Settings(_env_file=None, emailit_webhook_secret=SecretStr(SECRET))
    app = build_api_app(db_engine, None, settings)
    app.state.audiences = audiences = FakeAudiences(fail_at_call=2)
    body = batch(event(OFF, "obi@example.test", T1), event(ON, "ada@example.test", T2))
    async with client_for(app) as client:
        failed = await client.post(URL, content=body, headers=signed(body))
        assert await held(db_engine) == [("unsubscribed", "10:00")]
        retried = await client.post(URL, content=body, headers=signed(body))

    assert failed.status_code == 502
    assert retried.status_code == 200
    assert retried.json() == {"applied": 1}
    assert audiences.calls == ["stop_marketing", "resume_marketing", "resume_marketing"]
    assert audiences.resumed == ["ada@example.test"]
    assert await held(db_engine) == [("unsubscribed", "10:00"), ("resubscribed", "11:00")]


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
    [warning] = [
        r for r in caplog.records if r.getMessage() == "emailit marketing choices unreadable"
    ]
    assert warning.unreadable == 1  # type: ignore[attr-defined]


async def test_an_address_emailit_lacks_is_acknowledged_and_the_rest_applied(
    db_engine: AsyncEngine,
) -> None:
    """And leaves no row, so no hash outlives a purged contact."""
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
    # Nothing is kept for the address Emailit holds no contact for.
    assert [choice for choice, _ in await held(db_engine)] == ["unsubscribed"]
