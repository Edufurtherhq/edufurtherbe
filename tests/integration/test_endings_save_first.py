"""An ending is saved before Google is asked to remove its invite, and so is
everything a request or an offered time schedules (decision 402).

Tried just after the reply, then by the hourly settlement until the session
would have ended (#423), and never for a session that is still on.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from tests.integration.helpers.api_cancellation_refunds import cancel
from tests.integration.helpers.api_meeting_provisioning import (
    a_mentor_on,
    book,
    move_start,
    venue_of,
)
from tests.integration.helpers.api_notifications import queued
from tests.integration.helpers.api_response_deadline import a_request, make_overdue
from tests.integration.helpers.api_session_move import a_booking, move
from tests.integration.helpers.api_session_suggestions import another_slot, end_with_suggestion
from tests.integration.helpers.runtime_jobs import jobs_on
from tests.integration.helpers.session_setups import Vendors, retry, setup_row
from tests.integration.meeting_fakes import FakeCalendar

from app.domain.sessions import EXPIRY_KIND
from app.domain.suggestions import SUGGESTION_REMINDER_KIND
from app.infra.clients.meetings import NullCalendar
from app.infra.db import session_setups
from app.infra.db.session_setups import drain_setups
from app.infra.jobs import runner
from conftest import A_REASON

pytestmark = [pytest.mark.db, pytest.mark.asyncio]


async def event_of(engine: AsyncEngine, session_id: str) -> str | None:
    value = (await venue_of(engine, session_id))["external_calendar_event_id"]
    return None if value is None else str(value)


async def cancelled(
    client: httpx.AsyncClient, engine: AsyncEngine, tag: str, *, refused: Vendors | None = None
) -> str:
    """A confirmed session its mentee cancels, while Google refuses if asked to."""
    setup = await a_mentor_on(engine, tag, "daily")
    booked = await book(client, setup)
    if refused is not None:
        refused.calendar.refuses_cancel = True
    answer = await cancel(client, setup | booked, "mentee_headers")
    assert answer.status_code == 200, answer.text
    return str(booked["id"])


@pytest.fixture
def hourly(migrated_database: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The hourly settlement, an hour after whatever was tried, on this calendar."""
    monkeypatch.setattr(session_setups, "RETRY_GAP", dt.timedelta(0))

    async def run(calendar: FakeCalendar, *, dry_run: bool = False) -> dict[str, int]:
        monkeypatch.setattr(runner, "calendar_for", lambda _s: calendar)
        result = await jobs_on(migrated_database).run("settle-sessions", dry_run=dry_run)
        return dict(result.counts)

    return run


# --------------------------------------------------------------------------
# Endings
# --------------------------------------------------------------------------


async def test_a_cancelled_sessions_invite_is_removed_after_the_reply(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    session_id = await cancelled(api_client, db_engine, "es-ok")

    assert vendors.calendar.cancelled == ["event-1"]
    assert await event_of(db_engine, session_id) is None
    assert await setup_row(db_engine, session_id) == ("sent", 1, None)


async def test_an_invite_google_kept_is_removed_by_the_hourly_job(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors, hourly: Any
) -> None:
    session_id = await cancelled(api_client, db_engine, "es-job", refused=vendors)
    assert await event_of(db_engine, session_id) == "event-1"
    assert (await setup_row(db_engine, session_id))[2] == "its calendar invite may remain"
    calendar = FakeCalendar()

    counts = await hourly(calendar)

    assert (counts["sessions_set_up"], calendar.cancelled) == (1, ["event-1"])
    assert await event_of(db_engine, session_id) is None


async def test_an_invite_is_left_once_its_session_is_over(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    """Nobody can turn up to it any more, and removing it would email both
    parties a cancellation of something already over."""
    session_id = await cancelled(api_client, db_engine, "es-over", refused=vendors)
    await move_start(db_engine, session_id, 60 * 24)
    vendors.calendar.asked_to_cancel.clear()

    assert (await retry(db_engine, session_id, vendors))["skipped"] == 1

    assert vendors.calendar.asked_to_cancel == []


async def test_a_dead_grant_warns_and_keeps_the_id(
    api_client: httpx.AsyncClient,
    db_engine: AsyncEngine,
    vendors: Vendors,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The grant will not come back on its own, so somebody has to see it."""
    vendors.calendar.revoked = True
    with caplog.at_level(logging.INFO):
        session_id = await cancelled(api_client, db_engine, "es-dead")

    assert await event_of(db_engine, session_id) == "event-1"
    assert "platform calendar access revoked" in caplog.text


async def test_with_no_calendar_configured_the_handle_is_kept(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    """`NullCalendar` removes nothing and reports success; clearing the id on
    that would lose an event a configured calendar could still remove."""
    session_id = await cancelled(api_client, db_engine, "es-null", refused=vendors)
    vendors.calendar = NullCalendar()  # type: ignore[assignment]

    assert (await retry(db_engine, session_id, vendors))["failed"] == 1

    assert await event_of(db_engine, session_id) == "event-1"


async def test_setups_that_keep_failing_wait_behind_one_not_yet_tried(
    api_client: httpx.AsyncClient,
    db_engine: AsyncEngine,
    vendors: Vendors,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run has time for few when a vendor hangs, so in a fixed order the same
    ones would take every run."""
    monkeypatch.setattr(session_setups, "RETRY_GAP", dt.timedelta(0))
    failing = await cancelled(api_client, db_engine, "es-failing", refused=vendors)
    newer = await cancelled(api_client, db_engine, "es-newer", refused=vendors)
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE outbox_events SET attempts = 0 WHERE entity_id = :i AND status = 'pending'"
            ),
            {"i": newer},
        )
    order: list[str] = []

    async def note(_s: AsyncSession, session_id: UUID, _at: dt.datetime) -> bool:
        order.append(str(session_id))
        return True

    async with AsyncSession(db_engine) as session:
        await drain_setups(session, set_up=note)

    assert order == [newer, failing]


async def test_an_expired_request_with_an_invite_loses_it_in_the_same_run(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, hourly: Any
) -> None:
    """Only a request from the legacy app can carry one."""
    request = await a_request(db_engine, api_client, "es-expired")
    await make_overdue(db_engine, request["id"])
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE sessions SET external_calendar_event_id = 'evt-9' WHERE id = :i"),
            {"i": request["id"]},
        )
    calendar = FakeCalendar()

    assert (await hourly(calendar, dry_run=True))["expired_requests"] == 1
    assert calendar.asked_to_cancel == []
    assert (await hourly(calendar))["expired_requests"] == 1

    assert calendar.cancelled == ["evt-9"]
    assert await event_of(db_engine, request["id"]) is None


async def test_a_request_never_confirmed_owes_google_nothing(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    request = await a_request(db_engine, api_client, "es-never")
    before = len(await queued(db_engine, request["id"], setups=True))

    declined = await api_client.post(
        f"/api/v1/sessions/{request['id']}/decline", headers=request["mentor"], json=A_REASON
    )

    assert declined.status_code == 200, declined.text
    assert vendors.calendar.asked_to_cancel == []
    assert len(await queued(db_engine, request["id"], setups=True)) == before


# --------------------------------------------------------------------------
# A move
# --------------------------------------------------------------------------


async def test_a_moved_sessions_invite_goes_once_the_new_one_exists(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    """Neither party is left with no invite at all while Google is down."""
    booking = await a_booking(api_client, db_engine, "es-move")
    old = await event_of(db_engine, booking["id"])
    vendors.calendar.refuses_create = True

    moved = await move(api_client, booking, booking["starts"][2])

    assert moved.status_code == 201, moved.text
    new = moved.json()["id"]
    assert vendors.calendar.asked_to_cancel == []
    assert await event_of(db_engine, booking["id"]) == old is not None

    vendors.calendar.refuses_create = False
    assert (await retry(db_engine, new, vendors))["sent"] == 1
    assert (await retry(db_engine, booking["id"], vendors))["sent"] == 1
    assert vendors.calendar.cancelled == [old]


async def test_a_moved_sessions_invite_goes_when_the_new_one_gets_none(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    """The new session's setup is finished without an event, so none is coming."""
    booking = await a_booking(api_client, db_engine, "es-move-none")
    old = await event_of(db_engine, booking["id"])

    class MakesNone(FakeCalendar):
        def create_event(self, **_: Any) -> None:  # type: ignore[override]
            return None

    vendors.calendar = MakesNone()
    vendors.wire(api_client)
    moved = await move(api_client, booking, booking["starts"][2])

    assert await setup_row(db_engine, moved.json()["id"]) == ("sent", 1, None)
    assert vendors.calendar.cancelled == [old]


async def test_a_move_changes_the_invites_over_at_once(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    """Both are queued at one instant: the new one is made first."""
    booking = await a_booking(api_client, db_engine, "es-moved")

    moved = await move(api_client, booking, booking["starts"][2])

    assert await setup_row(db_engine, moved.json()["id"]) == ("sent", 1, None)
    assert await setup_row(db_engine, booking["id"]) == ("sent", 1, None)
    assert len(vendors.calendar.cancelled) == 1


# --------------------------------------------------------------------------
# What a request and an offered time schedule
# --------------------------------------------------------------------------


def scheduled(vendors: Vendors, session_id: str) -> list[str]:
    ours = [p["body"] for p in vendors.scheduler.published]
    return [body["kind"] for body in ours if body["session_id"] == session_id]


async def test_a_requests_callbacks_qstash_refused_are_scheduled_later(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    vendors.scheduler.fails = True
    request = await a_request(db_engine, api_client, "es-request")
    status, _, why = await setup_row(db_engine, request["id"])
    assert (status, str(why)[:5]) == ("pending", "0 of ")
    vendors.scheduler.fails = False

    assert (await retry(db_engine, request["id"], vendors))["sent"] == 1

    assert scheduled(vendors, request["id"])[-1] == EXPIRY_KIND


async def test_an_offers_reminder_qstash_refused_is_scheduled_later(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    request = await a_request(db_engine, api_client, "es-offer")
    at = await another_slot(api_client, request)
    vendors.scheduler.fails = True
    await end_with_suggestion(api_client, request, "decline", at)
    vendors.scheduler.fails = False
    vendors.scheduler.published.clear()

    assert (await retry(db_engine, request["id"], vendors))["sent"] == 1

    assert scheduled(vendors, request["id"]) == [SUGGESTION_REMINDER_KIND]


async def test_a_request_past_its_deadline_is_left_to_the_sweep(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    vendors.scheduler.fails = True
    request = await a_request(db_engine, api_client, "es-late")
    await make_overdue(db_engine, request["id"])
    vendors.scheduler.fails = False
    vendors.scheduler.published.clear()

    await retry(db_engine, request["id"], vendors)

    assert scheduled(vendors, request["id"]) == []
