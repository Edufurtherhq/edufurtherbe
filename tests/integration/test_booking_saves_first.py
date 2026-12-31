"""A booking is saved before anybody is called (decision 401).

The room, the invite and the reminders are made once the reply has gone, tried
again hourly when they fail, and made on the spot for a party at the door.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from dataclasses import dataclass, field
from functools import partial
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from tests.integration.helpers.api_attendance import settle
from tests.integration.helpers.api_cancellation_refunds import cancel
from tests.integration.helpers.api_meeting_provisioning import (
    a_mentor_on,
    book,
    move_start,
    venue_of,
)
from tests.integration.helpers.api_notifications import queued
from tests.integration.helpers.api_session_door import attendance_of, status_of
from tests.integration.helpers.entry_trouble import door_url
from tests.integration.helpers.qstash import BASE
from tests.integration.helpers.runtime_jobs import jobs_on
from tests.integration.meeting_fakes import FAKE_MEET, FakeCalendar, FakeDoor, fake_follow_ups
from tests.integration.scheduler_fakes import FakeScheduler

from app.core.config import Settings
from app.domain.notifications import SESSION_REMINDERS
from app.infra.clients.meetings import CalendarEvent, MeetingRoom, VenueUnavailableError, event_id
from app.infra.db import session_setups
from app.infra.db.outbox_delivery import deliver
from app.infra.db.session_setups import TRIES_BEFORE_ERROR, drain_setups
from app.infra.db.session_writer import FollowUps, set_up_session
from app.infra.jobs import runner
from app.infra.pacing import NO_DEADLINE, Deadline

pytestmark = [pytest.mark.db, pytest.mark.asyncio]


@dataclass
class Vendors:
    rooms: FakeDoor = field(default_factory=FakeDoor)
    calendar: FakeCalendar = field(default_factory=FakeCalendar)
    scheduler: FakeScheduler = field(default_factory=FakeScheduler)

    def wire(self, client: httpx.AsyncClient) -> Vendors:
        state = client._transport.app.state  # type: ignore[attr-defined]
        state.settings = state.settings.model_copy(update={"public_base_url": BASE})
        state.meeting_rooms = self.rooms
        state.calendar = self.calendar
        state.scheduler = self.scheduler
        return self

    @property
    def follow_ups(self) -> FollowUps:
        return fake_follow_ups(self.rooms, self.calendar, self.scheduler)


@pytest.fixture
def vendors(api_client: httpx.AsyncClient) -> Vendors:
    return Vendors().wire(api_client)


async def setup_row(engine: AsyncEngine, session_id: str) -> tuple[str, int, str | None]:
    (row,) = [r for r in await queued(engine, session_id) if r["destination"] == "session_setup"]
    return row["status"], row["attempts"], row["error_detail"]


async def retry(
    engine: AsyncEngine, session_id: str, vendors: Vendors, deadline: Deadline = NO_DEADLINE
) -> dict[str, int]:
    """The hourly sweep's step, for this session."""
    async with async_sessionmaker(engine)() as session:
        return await drain_setups(
            session,
            set_up=partial(set_up_session, follow_ups=vendors.follow_ups),
            entity_id=UUID(session_id),
            deadline=deadline,
        )


@pytest.mark.usefixtures("vendors")
async def test_the_reply_goes_before_any_vendor_is_called(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The venue's type is in the reply; the room follows a moment later."""
    booked = await book(api_client, await a_mentor_on(db_engine, "sf-reply", "daily"))

    assert (booked["meeting_provider"], booked["meeting_url"]) == ("daily", None)
    assert (await venue_of(db_engine, booked["id"]))["meeting_url"] == "https://ef.daily.co/room"
    assert await setup_row(db_engine, booked["id"]) == ("sent", 1, None)


async def test_a_mentors_own_link_is_in_the_reply(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    booked = await book(api_client, await a_mentor_on(db_engine, "sf-custom", "custom"))

    assert booked["meeting_url"] is not None
    assert vendors.rooms.calls == []


async def test_no_transaction_is_open_while_a_vendor_answers(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    """And the session is already saved, so a slow vendor holds no booking."""
    setup = await a_mentor_on(db_engine, "sf-open", "daily")
    loop = asyncio.get_running_loop()
    seen: dict[str, tuple[int, int]] = {}

    async def look(name: str) -> None:
        async with db_engine.connect() as conn:
            seen[name] = (
                await conn.scalar(
                    text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                        "AND state = 'idle in transaction' AND pid <> pg_backend_pid()"
                    )
                )
                or 0,
                await conn.scalar(
                    text("SELECT count(*) FROM sessions WHERE mentor_id = :m"),
                    {"m": setup["mentor"]},
                )
                or 0,
            )

    class Watched:
        """Looks at the database from inside every call to what it wraps."""

        def __init__(self, inner: Any) -> None:
            self.inner = inner

        def __getattr__(self, name: str) -> Any:
            def call(**kwargs: Any) -> Any:
                asyncio.run_coroutine_threadsafe(look(name), loop).result(10)
                return getattr(self.inner, name)(**kwargs)

            return call

    state = api_client._transport.app.state  # type: ignore[attr-defined]
    state.meeting_rooms = Watched(vendors.rooms)
    state.calendar = Watched(vendors.calendar)
    state.scheduler = Watched(vendors.scheduler)

    await book(api_client, setup)

    assert seen.keys() == {"create", "create_event", "schedule"}
    assert {open_ for open_, _ in seen.values()} == {0}
    assert {saved for _, saved in seen.values()} == {1}


async def test_a_failed_setup_is_finished_by_the_hourly_job(
    api_client: httpx.AsyncClient,
    db_engine: AsyncEngine,
    migrated_database: str,
    monkeypatch: pytest.MonkeyPatch,
    vendors: Vendors,
) -> None:
    vendors.rooms.refuses_create = vendors.calendar.refuses_create = True
    booked = await book(api_client, await a_mentor_on(db_engine, "sf-hourly", "daily"))
    assert await setup_row(db_engine, booked["id"]) == (
        "pending",
        1,
        "no video room, no calendar invite",
    )
    monkeypatch.setattr(runner, "rooms_for", lambda _s: FakeDoor())
    monkeypatch.setattr(runner, "calendar_for", lambda _s: FakeCalendar())
    just_tried = await jobs_on(migrated_database).run("settle-sessions")
    assert just_tried.counts["sessions_set_up"] == 0, "tried moments ago"
    monkeypatch.setattr(session_setups, "RETRY_GAP", dt.timedelta(0))

    result = await jobs_on(migrated_database).run("settle-sessions")

    assert (result.counts["sessions_set_up"], result.counts["setups_failed"]) == (1, 0)
    venue = await venue_of(db_engine, booked["id"])
    assert (venue["external_room_id"], venue["external_calendar_event_id"]) == ("room-1", "event-1")


async def test_a_dry_run_of_the_job_calls_no_vendor(
    api_client: httpx.AsyncClient,
    db_engine: AsyncEngine,
    migrated_database: str,
    monkeypatch: pytest.MonkeyPatch,
    vendors: Vendors,
) -> None:
    vendors.rooms.refuses_create = True
    booked = await book(api_client, await a_mentor_on(db_engine, "sf-dry", "daily"))
    monkeypatch.setattr(session_setups, "RETRY_GAP", dt.timedelta(0))
    rooms, calendar = FakeDoor(), FakeCalendar()
    monkeypatch.setattr(runner, "rooms_for", lambda _s: rooms)
    monkeypatch.setattr(runner, "calendar_for", lambda _s: calendar)

    await jobs_on(migrated_database).run("settle-sessions", dry_run=True)

    assert (rooms.calls, calendar.calls, calendar.asked_to_cancel) == ([], [], [])
    assert (await setup_row(db_engine, booked["id"]))[1] == 1


async def test_only_what_is_missing_is_asked_for_again(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    vendors.calendar.refuses_create = True
    booked = await book(api_client, await a_mentor_on(db_engine, "sf-only", "daily"))
    vendors.calendar.refuses_create = False

    assert (await retry(db_engine, booked["id"], vendors))["sent"] == 1

    assert len(vendors.rooms.calls) == 1
    assert (await venue_of(db_engine, booked["id"]))["external_calendar_event_id"] == "event-1"


async def test_a_setup_that_keeps_failing_is_one_error_and_still_tried(
    api_client: httpx.AsyncClient,
    db_engine: AsyncEngine,
    vendors: Vendors,
    caplog: pytest.LogCaptureFixture,
) -> None:
    vendors.rooms.refuses_create = True
    booked = await book(api_client, await a_mentor_on(db_engine, "sf-failing", "daily"))
    with caplog.at_level(logging.WARNING, logger="app.infra.db.session_setups"):
        for _ in range(TRIES_BEFORE_ERROR):
            await retry(db_engine, booked["id"], vendors)

    tries = TRIES_BEFORE_ERROR + 1
    assert await setup_row(db_engine, booked["id"]) == ("pending", tries, "no video room")
    assert len(vendors.rooms.calls) == tries
    assert [r.levelname for r in caplog.records].count("ERROR") == 1


async def test_a_setup_is_not_started_without_time_for_all_of_it(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    vendors.rooms.refuses_create = True
    booked = await book(api_client, await a_mentor_on(db_engine, "sf-time", "daily"))
    asked = len(vendors.rooms.calls)

    counts = await retry(
        db_engine, booked["id"], vendors, deadline=Deadline.after(dt.timedelta(seconds=60))
    )

    assert counts == {"sent": 0, "skipped": 0, "failed": 0}
    assert len(vendors.rooms.calls) == asked


async def test_a_setup_another_drain_finished_stays_finished(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    vendors.rooms.refuses_create = True
    booked = await book(api_client, await a_mentor_on(db_engine, "sf-two", "daily"))
    first = Vendors()

    async def beaten(session: Any, *_: Any) -> bool:
        await session.commit()
        await retry(db_engine, booked["id"], first)
        raise VenueUnavailableError("too late to matter")

    async with async_sessionmaker(db_engine)() as session:
        await drain_setups(session, set_up=beaten, entity_id=UUID(booked["id"]))

    assert (await setup_row(db_engine, booked["id"]))[0] == "sent"


@pytest.mark.parametrize(
    ("queued_ago", "kinds"),
    [
        # Queued a moment before the nudge was due: it still goes.
        (dt.timedelta(minutes=2), 1),
        # An hour's retry: the moment has passed, and saying it now would be late.
        (dt.timedelta(hours=1), 0),
    ],
    ids=["at-once", "a-late-retry"],
)
async def test_a_nudge_due_while_setting_up_is_sent_only_when_fresh(
    api_client: httpx.AsyncClient,
    db_engine: AsyncEngine,
    vendors: Vendors,
    queued_ago: dt.timedelta,
    kinds: int,
) -> None:
    booked = await book(api_client, await a_mentor_on(db_engine, "sf-fresh", "daily"))
    vendors.scheduler.published.clear()
    # The last nudge fell due a minute ago.
    last = min(reminder.before for reminder in SESSION_REMINDERS)
    starts_in = last - dt.timedelta(minutes=1)
    await move_start(db_engine, booked["id"], -int(starts_in.total_seconds() // 60))

    async with async_sessionmaker(db_engine)() as session:
        await set_up_session(
            session,
            UUID(booked["id"]),
            dt.datetime.now(dt.UTC) - queued_ago,
            follow_ups=vendors.follow_ups,
        )

    assert len(vendors.scheduler.published) == kinds


async def test_reminders_that_were_refused_are_scheduled_by_the_retry(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    vendors.scheduler.fails = True
    booked = await book(api_client, await a_mentor_on(db_engine, "sf-remind", "daily"))
    assert "reminders scheduled" in str((await setup_row(db_engine, booked["id"]))[2])
    vendors.scheduler.fails = False

    assert (await retry(db_engine, booked["id"], vendors))["sent"] == 1

    assert {p["body"]["session_id"] for p in vendors.scheduler.published} == {booked["id"]}


async def test_a_retry_keeps_the_venue_that_was_booked(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    """A confirmed session keeps the venue it was sent (decision 236), so a
    mentor who changes theirs before the retry changes nothing here."""
    vendors.rooms.refuses_create = True
    setup = await a_mentor_on(db_engine, "sf-venue", "daily")
    booked = await book(api_client, setup)
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE mentor_conferencing_options SET provider = 'google_meet' WHERE user_id = :u"
            ),
            {"u": setup["mentor"]},
        )
    vendors.rooms.refuses_create = False

    await retry(db_engine, booked["id"], vendors)

    venue = await venue_of(db_engine, booked["id"])
    assert (venue["meeting_provider"], venue["external_room_id"]) == ("daily", "room-1")


async def test_a_session_cancelled_before_the_retry_gets_nothing(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    vendors.rooms.refuses_create = vendors.calendar.refuses_create = True
    setup = await a_mentor_on(db_engine, "sf-cancelled", "daily")
    booked = await book(api_client, setup)
    await cancel(api_client, setup | booked, "mentee_headers")
    vendors.rooms.refuses_create = vendors.calendar.refuses_create = False
    made = len(vendors.rooms.calls), len(vendors.calendar.calls)

    assert (await retry(db_engine, booked["id"], vendors))["skipped"] == 1

    assert (len(vendors.rooms.calls), len(vendors.calendar.calls)) == made
    # Google may have made the event and lost the answer, so it is withdrawn by
    # the id it would have.
    assert vendors.calendar.cancelled == [event_id(booked["id"])]


async def test_an_invite_that_may_remain_is_withdrawn_later(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    vendors.calendar.refuses_create = True
    setup = await a_mentor_on(db_engine, "sf-remains", "daily")
    booked = await book(api_client, setup)
    await cancel(api_client, setup | booked, "mentee_headers")
    vendors.calendar.refuses_cancel = True

    assert (await retry(db_engine, booked["id"], vendors))["failed"] == 1
    vendors.calendar.refuses_cancel = False
    assert (await retry(db_engine, booked["id"], vendors))["skipped"] == 1

    assert vendors.calendar.cancelled == [event_id(booked["id"])]


async def test_a_press_with_no_room_still_counts_when_one_is_made_later(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    """The mentor came and there was nowhere to be seen; the room made for the
    mentee afterwards must not turn that into an absence and a refund."""
    vendors.rooms.refuses_create = True
    setup = await a_mentor_on(db_engine, "sf-came", "daily")
    booked = await book(api_client, setup)
    await move_start(db_engine, booked["id"], 1)
    join = f"/api/v1/sessions/{booked['id']}/join"
    assert (await api_client.post(join, headers=setup["mentor_headers"])).status_code == 200
    vendors.rooms.refuses_create = False
    assert (await api_client.post(join, headers=setup["mentee_headers"])).status_code == 200
    await move_start(db_engine, booked["id"], 60 * 30)

    await settle(db_engine)

    rows = await attendance_of(db_engine, booked["id"])
    assert {r["role"]: r["attendance_status"] for r in rows} == {
        "mentor": "attended",
        # A room was there for them, and Daily never saw them in it.
        "mentee": "no_show",
    }


async def test_a_failed_message_does_not_stop_the_setup(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    vendors.rooms.refuses_create = True
    booked = await book(api_client, await a_mentor_on(db_engine, "sf-mail", "daily"))
    vendors.rooms.refuses_create = False
    async with db_engine.connect() as conn:
        ids = list(
            await conn.scalars(
                text("SELECT id FROM outbox_events WHERE entity_id = :i"), {"i": booked["id"]}
            )
        )

    await deliver(
        async_sessionmaker(db_engine),
        notifier=object(),  # not a notifier: sending raises
        web_push=None,
        settings=Settings(_env_file=None),
        ids=ids,
        set_up=partial(set_up_session, follow_ups=vendors.follow_ups),
    )

    assert (await setup_row(db_engine, booked["id"]))[0] == "sent"


async def test_a_session_cancelled_while_google_answers_loses_its_invite(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    """The cancellation found no event to remove, so the setup removes it."""
    vendors.calendar.refuses_create = True
    setup = await a_mentor_on(db_engine, "sf-race", "daily")
    booked = await book(api_client, setup)
    loop = asyncio.get_running_loop()

    class Slow(FakeCalendar):
        def create_event(self, **kwargs: Any) -> CalendarEvent:
            work = cancel(api_client, setup | booked, "mentee_headers")
            asyncio.run_coroutine_threadsafe(work, loop).result(10)
            return super().create_event(**kwargs)

    vendors.calendar = Slow()

    await retry(db_engine, booked["id"], vendors)

    assert await status_of(db_engine, booked["id"]) == "cancelled"
    assert vendors.calendar.cancelled == ["event-1"]
    assert (await venue_of(db_engine, booked["id"]))["external_calendar_event_id"] is None


async def test_a_session_already_over_is_put_on_no_calendar(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    vendors.calendar.refuses_create = True
    booked = await book(api_client, await a_mentor_on(db_engine, "sf-over", "daily"))
    await move_start(db_engine, booked["id"], 90)
    asked = len(vendors.calendar.calls)

    await retry(db_engine, booked["id"], vendors)

    assert len(vendors.calendar.calls) == asked


async def test_a_move_to_meet_during_the_room_call_stands(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    vendors.rooms.refuses_create = True
    booked = await book(api_client, await a_mentor_on(db_engine, "sf-moved", "daily"))
    loop = asyncio.get_running_loop()

    async def move_to_meet() -> None:
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE sessions SET meeting_provider = 'google_meet', meeting_url = :u "
                    "WHERE id = :i"
                ),
                {"u": FAKE_MEET, "i": booked["id"]},
            )

    class Slow(FakeDoor):
        def create(self, **kwargs: Any) -> MeetingRoom:
            asyncio.run_coroutine_threadsafe(move_to_meet(), loop).result(10)
            return super().create(**kwargs)

    vendors.rooms = Slow()

    await retry(db_engine, booked["id"], vendors)

    venue = await venue_of(db_engine, booked["id"])
    assert (venue["meeting_provider"], venue["meeting_url"]) == ("google_meet", FAKE_MEET)
    assert venue["external_room_id"] is None


@pytest.mark.parametrize(
    ("path", "field_name", "expected"),
    [
        ("join", "meeting_url", "https://ef.daily.co/room?t=minted-token"),
        ("door", "meeting_url", "https://ef.daily.co/room?t=minted-token"),
        ("call-token", "meeting_token", "minted-token"),
    ],
)
async def test_a_missing_room_is_made_for_whoever_arrives(
    api_client: httpx.AsyncClient,
    db_engine: AsyncEngine,
    vendors: Vendors,
    path: str,
    field_name: str,
    expected: str,
) -> None:
    vendors.rooms.refuses_create = True
    setup = await a_mentor_on(db_engine, f"sf-at-{path}", "daily")
    booked = await book(api_client, setup)
    await move_start(db_engine, booked["id"], 1)
    vendors.rooms.refuses_create = False

    response = await api_client.post(
        f"/api/v1/sessions/{booked['id']}/{path}", headers=setup["mentee_headers"]
    )

    assert response.status_code == 200, response.text
    assert response.json()[field_name] == expected
    assert (await venue_of(db_engine, booked["id"]))["external_room_id"] == "room-1"


async def test_a_call_page_whose_room_cannot_be_made_is_an_upstream_error(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    """Never "not a video call", which would send them somewhere else."""
    vendors.rooms.refuses_create = True
    setup = await a_mentor_on(db_engine, "sf-still-down", "daily")
    booked = await book(api_client, setup)
    await move_start(db_engine, booked["id"], 1)

    response = await api_client.post(
        f"/api/v1/sessions/{booked['id']}/call-token", headers=setup["mentee_headers"]
    )

    assert response.status_code == 502, response.text


async def test_a_meet_whose_invite_failed_is_made_at_the_door(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    """A Meet hangs on the calendar event, so the event is made first."""
    vendors.calendar.refuses_create = True
    setup = await a_mentor_on(db_engine, "sf-meet", "google_meet")
    booked = await book(api_client, setup)
    await move_start(db_engine, booked["id"], 1)
    vendors.calendar.refuses_create = False

    response = await api_client.post(door_url(booked), headers=setup["mentee_headers"])

    assert response.status_code == 200, response.text
    assert response.json()["meeting_url"].startswith(FAKE_MEET)
    assert (await venue_of(db_engine, booked["id"]))["external_calendar_event_id"] == "event-1"


async def test_a_request_waiting_for_the_mentor_is_set_up_when_accepted(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, vendors: Vendors
) -> None:
    setup = await a_mentor_on(db_engine, "sf-accept", "daily", confirmation=True)
    booked = await book(api_client, setup)
    assert vendors.rooms.calls == [] and vendors.calendar.calls == []

    accepted = await api_client.post(
        f"/api/v1/sessions/{booked['id']}/accept", headers=setup["mentor_headers"]
    )

    assert accepted.status_code < 300, accepted.text
    venue = await venue_of(db_engine, booked["id"])
    assert (venue["external_room_id"], venue["external_calendar_event_id"]) == ("room-1", "event-1")
