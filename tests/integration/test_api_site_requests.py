"""`POST /api/v1/site/requests`: the public site's three forms (PRD 36).

**What carries weight**: a form is stored and emailed once, to the inbox its
kind belongs to; a refused, trapped or limited one stores and sends nothing;
off, the route does not exist; and a person's requests go with their account.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from tests.integration.helpers.api_notifications import Recorder, sweep

from app.api.deps.site import SITE_REQUESTS_PER_DAY, SITE_REQUESTS_PER_HOUR
from app.core.config import Settings
from app.domain.messages import build_variables
from app.domain.notifications import Notification
from app.domain.rate_limits import SlidingWindow
from app.infra.db.site_requests import forget_site_requests
from conftest import build_api_app, client_for, execute_sql, scalar

pytestmark = [pytest.mark.db, pytest.mark.anyio]

URL = "/api/v1/site/requests"
PARTNERSHIPS = "partnerships@example.com"
NOMINATIONS = "nominations@example.com"
SUPPORT = "support@example.com"

PARTNER = {
    "kind": "partner",
    "name": " Ada  Obi ",
    "organization": "Unilag",
    "work_email": "Ada@Unilag.example.com",
    "partnership_kind": "university",
    "message": "Hello.\nWe would like to talk.",
}
NOMINATION = {
    "kind": "nomination",
    "nominator_name": "Ben",
    "nominator_email": "ben@example.com",
    "nominee_name": "Chi Eze",
    "nominee_linkedin": "https://linkedin.com/in/chi-eze/",
    "nominee_agreed": True,
}
PAID = {"kind": "paid_interest", "name": "Dayo", "email": "dayo@example.com", "reason": "Visas"}


def settings(**changes: Any) -> Settings:
    return Settings(
        _env_file=None,
        **{
            "site_requests_enabled": True,
            "partnerships_inbox": PARTNERSHIPS,
            "nominations_inbox": NOMINATIONS,
            "support_inbox": SUPPORT,
            "email_templates": {str(Notification.SITE_REQUEST_RECEIVED): "emailit:tem_1"},
            **changes,
        },
    )


@pytest.fixture(name="site")
async def site_fixture(db_engine: AsyncEngine) -> AsyncIterator[httpx.AsyncClient]:
    await execute_sql(db_engine, "DELETE FROM site_requests")
    async with client_for(build_api_app(db_engine, None, settings())) as client:
        yield client


async def stored(engine: AsyncEngine) -> list[dict[str, Any]]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT id, kind, payload, contact_email FROM site_requests ORDER BY id")
        )
        return [dict(row) for row in rows.mappings()]


async def sent(engine: AsyncEngine, **changes: Any) -> list[dict[str, Any]]:
    """What the sweep sends of these requests, as the provider receives it."""
    recorder = Recorder()
    await sweep(engine, recorder, settings=settings(**changes))
    return [m for m in recorder.sent if m["notification"] == Notification.SITE_REQUEST_RECEIVED]


async def test_a_partner_request_is_stored_as_checked(
    site: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    response = await site.post(URL, json=PARTNER)

    assert (response.status_code, response.content) == (202, b"")
    [row] = await stored(db_engine)
    assert row["kind"] == "partner"
    assert row["contact_email"] == "ada@unilag.example.com"
    assert row["payload"] == {
        "name": "Ada Obi",
        "organization": "Unilag",
        "work_email": "ada@unilag.example.com",
        "partnership_kind": "university",
        "message": "Hello.\nWe would like to talk.",
    }


async def test_a_nomination_keeps_the_link_in_its_one_form(
    site: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    assert (await site.post(URL, json=NOMINATION)).status_code == 202

    [row] = await stored(db_engine)
    assert row["contact_email"] == "ben@example.com"
    assert row["payload"]["nominee_linkedin"] == "https://www.linkedin.com/in/chi-eze"
    assert row["payload"]["nominee_agreed"] is True


@pytest.mark.parametrize("reason", [{}, {"reason": None}, {"reason": "  "}])
async def test_paid_interest_needs_no_reason(
    site: httpx.AsyncClient, db_engine: AsyncEngine, reason: dict[str, Any]
) -> None:
    """Left out, so the team's email has no empty line for it."""
    body = {key: value for key, value in PAID.items() if key != "reason"} | reason

    assert (await site.post(URL, json=body)).status_code == 202

    [row] = await stored(db_engine)
    assert row["payload"] == {"name": "Dayo", "email": "dayo@example.com"}
    [message] = await sent(db_engine)
    filled = build_variables(["requestDetails"], message["context"])
    assert filled["requestDetails"] == "Name: Dayo\nEmail: dayo@example.com"


@pytest.mark.parametrize(
    ("body", "inbox", "title", "words"),
    [
        (PARTNER, PARTNERSHIPS, "[Site] partner: Ada Obi", "Organization: Unilag"),
        (NOMINATION, NOMINATIONS, "[Site] nomination: Ben", "They have agreed: Yes"),
        (PAID, SUPPORT, "[Site] paid interest: Dayo", "Reason: Visas"),
    ],
)
async def test_each_form_is_emailed_once_to_its_own_inbox(
    site: httpx.AsyncClient,
    db_engine: AsyncEngine,
    body: dict[str, Any],
    inbox: str,
    title: str,
    words: str,
) -> None:
    await site.post(URL, json=body)

    [message] = await sent(db_engine)
    assert message["to"] == inbox
    filled = build_variables(["requestTitle", "requestDetails"], message["context"])
    assert filled["requestTitle"] == title
    assert words in filled["requestDetails"].split("\n")
    assert await sent(db_engine) == []


async def test_a_request_deleted_before_the_send_is_not_emailed(
    site: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    await site.post(URL, json=PAID)
    await execute_sql(db_engine, "DELETE FROM site_requests")

    assert await sent(db_engine) == []


@pytest.mark.parametrize(
    ("body", "pointer"),
    [
        ({**PARTNER, "work_email": "not-an-address"}, "/work_email"),
        ({**PARTNER, "name": "a" * 121}, "/name"),
        ({**PARTNER, "name": "  "}, "/name"),
        ({**PARTNER, "message": "a" * 2001}, "/message"),
        ({**PARTNER, "partnership_kind": "bank"}, "/partnership_kind"),
        ({k: v for k, v in PARTNER.items() if k != "organization"}, "/organization"),
        ({**NOMINATION, "nominee_linkedin": "https://example.com/chi"}, "/nominee_linkedin"),
        ({**PAID, "reason": "a" * 501}, "/reason"),
        ({**PAID, "extra": "x"}, "/extra"),
        ({**NOMINATION, "nominee_linkedin": ""}, "/nominee_linkedin"),
        ({**NOMINATION, "nominee_linkedin": "", "nominee_email": "no"}, "/nominee_email"),
        ({**PAID, "kind": "bribe"}, "/kind"),
        ({k: v for k, v in PAID.items() if k != "kind"}, "/kind"),
    ],
)
async def test_a_bad_field_is_named_as_the_form_sent_it(
    site: httpx.AsyncClient, db_engine: AsyncEngine, body: dict[str, Any], pointer: str
) -> None:
    response = await site.post(URL, json=body)

    assert response.status_code == 422
    assert [error["pointer"] for error in response.json()["errors"]] == [pointer]
    assert "bribe" not in response.text
    assert "SiteRequestKind" not in response.text
    assert await stored(db_engine) == []


async def test_a_nominee_is_reachable_by_email_alone(
    site: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    by_email = {**NOMINATION, "nominee_linkedin": "", "nominee_email": "Chi@example.com"}

    assert (await site.post(URL, json=by_email)).status_code == 202
    [row] = await stored(db_engine)
    assert row["payload"]["nominee_email"] == "chi@example.com"


async def test_the_inbox_is_the_one_set_when_the_email_goes(
    site: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    await site.post(URL, json=PAID)

    [message] = await sent(db_engine, support_inbox="new@example.com")

    assert message["to"] == "new@example.com"


async def test_with_no_inbox_left_the_row_is_skipped_and_the_form_kept(
    site: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    await site.post(URL, json=PAID)

    assert await sent(db_engine, support_inbox=None) == []

    assert len(await stored(db_engine)) == 1
    status = "SELECT status FROM outbox_events WHERE entity_type = 'site_request' ORDER BY id DESC"
    assert await scalar(db_engine, status + " LIMIT 1") == "skipped"


async def test_a_form_whose_email_cannot_be_queued_is_not_stored(
    site: httpx.AsyncClient, db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_: object, **__: object) -> None:
        raise RuntimeError("the queue is down")

    monkeypatch.setattr("app.api.deps.site.enqueue_to_inbox", broken)

    with pytest.raises(RuntimeError, match="the queue is down"):
        await site.post(URL, json=PAID)

    assert await stored(db_engine) == []


async def test_a_filled_hidden_field_is_thanked_and_dropped(
    site: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    response = await site.post(URL, json={**PAID, "website": "https://spam.example"})

    assert (response.status_code, response.content) == (202, b"")
    assert await stored(db_engine) == []
    assert await sent(db_engine) == []


async def test_one_address_is_limited_and_another_is_not(
    site: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    here, there = {"X-Forwarded-For": "203.0.113.7, 10.0.0.1"}, {"X-Forwarded-For": "203.0.113.8"}
    # A refused form costs nothing: somebody correcting a typo is not a flood.
    await site.post(URL, json={**PAID, "email": "no"}, headers=here)
    for _ in range(SITE_REQUESTS_PER_HOUR):
        assert (await site.post(URL, json=PAID, headers=here)).status_code == 202

    refused = await site.post(URL, json=PAID, headers=here)

    assert refused.status_code == 429
    assert int(refused.headers["Retry-After"]) >= 1
    assert (await site.post(URL, json=PAID, headers=there)).status_code == 202
    assert len(await stored(db_engine)) == SITE_REQUESTS_PER_HOUR + 1


async def test_the_day_s_limit_holds_after_the_hour_s_frees(db_engine: AsyncEngine) -> None:
    app = build_api_app(db_engine, None, settings())
    app.state.site_request_hours.limit = SITE_REQUESTS_PER_DAY + 5
    async with client_for(app) as client:
        answers = [
            (await client.post(URL, json=PAID)).status_code
            for _ in range(SITE_REQUESTS_PER_DAY + 1)
        ]

    assert answers == [202] * SITE_REQUESTS_PER_DAY + [429]


async def test_a_flood_from_many_addresses_is_capped(db_engine: AsyncEngine) -> None:
    await execute_sql(db_engine, "DELETE FROM site_requests")
    app = build_api_app(db_engine, None, settings())
    app.state.site_requests_budget = SlidingWindow(1, window_seconds=3600.0)
    async with client_for(app) as client:
        answers = [
            (await client.post(URL, json=PAID, headers={"X-Forwarded-For": f"203.0.113.{n}"}))
            for n in range(2)
        ]

    assert [answer.status_code for answer in answers] == [202, 429]
    assert len(await stored(db_engine)) == 1


async def test_a_refusal_by_one_limit_spends_nothing_of_another(db_engine: AsyncEngine) -> None:
    """The shared limit full, then freed: the address still has all of its own."""
    app = build_api_app(db_engine, None, settings())
    app.state.site_requests_budget = full = SlidingWindow(1, window_seconds=3600.0)
    assert full.allow(time.monotonic())
    async with client_for(app) as client:
        for _ in range(SITE_REQUESTS_PER_HOUR):
            assert (await client.post(URL, json=PAID)).status_code == 429
        app.state.site_requests_budget = SlidingWindow(100, window_seconds=3600.0)
        answers = [
            (await client.post(URL, json=PAID)).status_code for _ in range(SITE_REQUESTS_PER_HOUR)
        ]

    assert answers == [202] * SITE_REQUESTS_PER_HOUR


async def test_switched_off_the_route_does_not_exist(db_engine: AsyncEngine) -> None:
    app = build_api_app(db_engine, None, settings(site_requests_enabled=False))
    async with client_for(app) as client:
        assert (await client.post(URL, json=PAID)).status_code == 404
        assert (await client.post(URL, json={})).status_code == 404


async def test_a_person_s_requests_can_be_forgotten_by_address(
    site: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    await site.post(URL, json=PAID)
    await site.post(URL, json=PARTNER)
    await site.post(URL, json={**NOMINATION, "nominee_email": "dayo@example.com"})

    async with async_sessionmaker(db_engine)() as session:
        await forget_site_requests(session, "Dayo@Example.com")
        await session.commit()

    assert [row["contact_email"] for row in await stored(db_engine)] == ["ada@unilag.example.com"]
