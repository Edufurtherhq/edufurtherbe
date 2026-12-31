"""Upcoming sessions the legacy load brought in are confirmed in the new app
(decision 366): a room, an invite and the four reminders, as `on_confirmed`
gives a booking, and only for the sessions that need it."""

from __future__ import annotations

import datetime as dt
from dataclasses import replace
from typing import Any

import httpx
import pytest
from scripts.confirm_migrated_sessions import run
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from tests.integration.helpers.api_meeting_provisioning import a_mentor_on, book, venue_of
from tests.integration.helpers.api_notifications import queued
from tests.integration.helpers.qstash import BASE
from tests.integration.meeting_fakes import FakeCalendar, FakeRooms, fake_follow_ups
from tests.integration.scheduler_fakes import FakeScheduler

from app.core.config import Settings
from app.domain.messages import session_page_url
from app.domain.notifications import SESSION_REMINDERS
from app.infra.clients.meetings import MeetingRoom
from app.infra.db.session_writer import (
    REMINDER_CALLBACK_PATH,
    FollowUps,
    migrated_to_confirm,
)

pytestmark = [pytest.mark.db, pytest.mark.asyncio]


@pytest.fixture
def engine(db_engine: AsyncEngine) -> AsyncEngine:
    return db_engine


CALLBACK = f"{BASE}{REMINDER_CALLBACK_PATH}"
#: A mentor's personal Meet room as the legacy app stored it: no scheme.
LEGACY_LINK = "meet.google.com/abc-defg-hij"


SETTINGS = Settings(_env_file=None)


def follow_ups() -> tuple[FollowUps, FakeRooms, FakeCalendar, FakeScheduler]:
    rooms, calendar, scheduler = FakeRooms(), FakeCalendar(), FakeScheduler()
    wired = fake_follow_ups(rooms, calendar, scheduler)
    return wired, rooms, calendar, scheduler


async def booked(
    api_client: httpx.AsyncClient, engine: AsyncEngine, tag: str, provider: str = "daily"
) -> str:
    """A confirmed session booked through the API, its venue on fakes."""
    app = api_client._transport.app  # type: ignore[attr-defined]
    app.state.meeting_rooms, app.state.calendar = FakeRooms(), FakeCalendar()
    return str((await book(api_client, await a_mentor_on(engine, tag, provider)))["id"])


class NamedRooms(FakeRooms):
    """Keeps the name it was asked for as the room's handle, as Daily does."""

    def create(self, *, name: str, opens_at: dt.datetime, closes_at: dt.datetime) -> MeetingRoom:
        super().create(name=name, opens_at=opens_at, closes_at=closes_at)
        return MeetingRoom(url=f"https://ef.daily.co/{name}", external_id=name)


async def as_loaded(engine: AsyncEngine, session_id: str, **changes: Any) -> None:
    """Make a session look as the legacy load leaves one: a legacy id, the
    mentor's old link, no room or calendar event of the new app's."""
    values = {
        "legacy": f"legacy-{session_id}",
        "url": LEGACY_LINK,
        "status": "confirmed",
        "event": None,
        "starts": None,
    } | changes
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE sessions SET legacy_bubble_id = :legacy, meeting_provider = NULL,"
                " meeting_url = :url, external_room_id = 'legacyroomtoken0001',"
                " external_calendar_event_id = :event, status = :status,"
                " starts_at = COALESCE(CAST(:starts AS timestamptz), starts_at) WHERE id = :i"
            ),
            values | {"i": session_id},
        )


async def listed(engine: AsyncEngine) -> list[str]:
    async with async_sessionmaker(engine)() as session:
        due = await migrated_to_confirm(session, now=dt.datetime.now(dt.UTC))
    return [str(session_id) for session_id, _ in due]


async def test_only_upcoming_confirmed_migrated_sessions_without_an_event_are_listed(
    api_client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    owed = await booked(api_client, engine, "cm-owed")
    await as_loaded(engine, owed)
    # Booked in the new app, its invite failed: no event, but no legacy id.
    native = await booked(api_client, engine, "cm-native")
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE sessions SET external_calendar_event_id = NULL WHERE id = :i"),
            {"i": native},
        )
    past = await booked(api_client, engine, "cm-past")
    await as_loaded(engine, past, starts=dt.datetime.now(dt.UTC) - dt.timedelta(hours=2))
    cancelled = await booked(api_client, engine, "cm-cancelled")
    await as_loaded(engine, cancelled, status="cancelled")
    done = await booked(api_client, engine, "cm-done")
    await as_loaded(engine, done, event="evt-already")
    # No offering: `set_venue` gives it none, so it is not listed.
    unoffered = await booked(api_client, engine, "cm-unoffered")
    await as_loaded(engine, unoffered)
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE sessions SET session_type_id = NULL WHERE id = :i"), {"i": unoffered}
        )

    found = await listed(engine)

    assert owed in found
    assert not {native, past, cancelled, done, unoffered} & set(found)


async def test_apply_gives_a_room_an_invite_and_the_reminders_then_lists_none(
    api_client: httpx.AsyncClient, engine: AsyncEngine, capsys: pytest.CaptureFixture[str]
) -> None:
    session_id = await booked(api_client, engine, "cm-apply")
    await as_loaded(engine, session_id)
    wired, rooms, calendar, scheduler = follow_ups()

    assert await run(apply=True, engine=engine, follow_ups=wired, settings=SETTINGS) == 0

    venue = await venue_of(engine, session_id)
    assert venue["meeting_provider"] == "daily"
    assert venue["meeting_url"] == "https://ef.daily.co/room"
    assert venue["external_room_id"] == "room-1"
    assert venue["external_calendar_event_id"] == "event-1"
    assert len(rooms.calls) == 1
    assert calendar.calls[0]["join_url"] == session_page_url("https://app.example.test", session_id)
    ours = [p for p in scheduler.published if p["body"]["session_id"] == session_id]
    assert [p["body"]["kind"] for p in ours] == [r.kind for r in SESSION_REMINDERS]
    assert {p["url"] for p in ours} == {CALLBACK}
    assert session_id not in await listed(engine)
    assert "confirmed: 1, incomplete: 0" in capsys.readouterr().out


async def test_a_dry_run_lists_and_changes_nothing(
    api_client: httpx.AsyncClient, engine: AsyncEngine, capsys: pytest.CaptureFixture[str]
) -> None:
    session_id = await booked(api_client, engine, "cm-dry")
    await as_loaded(engine, session_id)
    wired, rooms, calendar, scheduler = follow_ups()

    assert await run(apply=False, engine=engine, follow_ups=wired, settings=SETTINGS) == 0

    assert session_id in capsys.readouterr().out
    assert (await venue_of(engine, session_id))["meeting_url"] == LEGACY_LINK
    assert not rooms.calls and not calendar.calls and not scheduler.published
    assert session_id in await listed(engine)


async def test_a_meet_offering_drops_the_legacy_room_and_waits_for_its_own_meet(
    api_client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    """Left in place, the mentor's reused personal room would be handed out for
    good: a Meet is only added to a session with no link."""
    session_id = await booked(api_client, engine, "cm-meet", "google_meet")
    await as_loaded(engine, session_id)
    wired, *_ = follow_ups()

    assert await run(apply=True, engine=engine, follow_ups=wired, settings=SETTINGS) == 0

    venue = await venue_of(engine, session_id)
    assert venue["meeting_provider"] == "google_meet"
    assert venue["meeting_url"] is None
    assert venue["external_room_id"] is None
    assert venue["external_calendar_event_id"] == "event-1"


async def test_a_failed_room_is_reported_and_hands_out_no_legacy_link(
    api_client: httpx.AsyncClient, engine: AsyncEngine, capsys: pytest.CaptureFixture[str]
) -> None:
    session_id = await booked(api_client, engine, "cm-noroom")
    await as_loaded(engine, session_id)
    wired, *_ = follow_ups()
    wired = replace(wired, rooms=FakeRooms(refuses_create=True))

    assert await run(apply=True, engine=engine, follow_ups=wired, settings=SETTINGS) == 1

    venue = await venue_of(engine, session_id)
    assert venue["meeting_url"] is None
    assert f"{session_id}: no video room" in capsys.readouterr().out


async def test_a_failed_invite_is_reported_and_a_rerun_gives_it(
    api_client: httpx.AsyncClient, engine: AsyncEngine, capsys: pytest.CaptureFixture[str]
) -> None:
    session_id = await booked(api_client, engine, "cm-noinvite")
    await as_loaded(engine, session_id)
    rooms = NamedRooms()
    wired, *_ = follow_ups()
    wired = replace(wired, rooms=rooms, calendar=FakeCalendar(refuses_create=True))

    assert await run(apply=True, engine=engine, follow_ups=wired, settings=SETTINGS) == 1
    assert f"{session_id}: no calendar invite" in capsys.readouterr().out
    assert (await venue_of(engine, session_id))["external_room_id"] == rooms.calls[0]["name"]

    # The room is asked for again under its own name, which reads it back.
    assert session_id in await listed(engine)
    wired = replace(wired, calendar=FakeCalendar())
    assert await run(apply=True, engine=engine, follow_ups=wired, settings=SETTINGS) == 0
    assert (await venue_of(engine, session_id))["external_room_id"] == rooms.calls[0]["name"]
    assert session_id not in await listed(engine)


async def test_a_rerun_that_fails_again_is_one_unfinished_setup(
    api_client: httpx.AsyncClient, engine: AsyncEngine, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two would ask every vendor twice an hour and be counted twice."""
    session_id = await booked(api_client, engine, "cm-twice")
    await as_loaded(engine, session_id)
    wired, *_ = follow_ups()
    calendar = FakeCalendar(refuses_create=True)
    wired = replace(wired, calendar=calendar)
    assert await run(apply=True, engine=engine, follow_ups=wired, settings=SETTINGS) == 1
    capsys.readouterr()

    assert await run(apply=True, engine=engine, follow_ups=wired, settings=SETTINGS) == 1

    assert "incomplete: 1" in capsys.readouterr().out
    assert len(calendar.calls) == 2
    owed = [r["status"] for r in await queued(engine, session_id, setups=True)]
    assert owed.count("pending") == 1


async def test_a_rerun_with_daily_down_keeps_the_room_already_made(
    api_client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    """Losing it would leave Join handing out an address nobody can open."""
    session_id = await booked(api_client, engine, "cm-keeproom")
    await as_loaded(engine, session_id)
    wired, *_ = follow_ups()
    first = replace(wired, rooms=NamedRooms(), calendar=FakeCalendar(refuses_create=True))
    assert await run(apply=True, engine=engine, follow_ups=first, settings=SETTINGS) == 1
    before = await venue_of(engine, session_id)

    again = replace(wired, rooms=FakeRooms(refuses_create=True), calendar=FakeCalendar())
    assert await run(apply=True, engine=engine, follow_ups=again, settings=SETTINGS) == 0

    after = await venue_of(engine, session_id)
    assert before["external_room_id"] is not None
    assert (after["external_room_id"], after["meeting_url"]) == (
        before["external_room_id"],
        before["meeting_url"],
    )


async def test_a_room_already_made_is_not_the_link_of_an_offering_now_on_meet(
    api_client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    """A Daily address with no token opens for nobody; the Meet comes later."""
    session_id = await booked(api_client, engine, "cm-tomeet")
    await as_loaded(engine, session_id)
    wired, *_ = follow_ups()
    first = replace(wired, rooms=NamedRooms(), calendar=FakeCalendar(refuses_create=True))
    assert await run(apply=True, engine=engine, follow_ups=first, settings=SETTINGS) == 1
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE mentor_conferencing_options SET provider = 'google_meet'"
                " WHERE user_id = (SELECT mentor_id FROM sessions WHERE id = :i)"
            ),
            {"i": session_id},
        )

    assert (
        await run(
            apply=True,
            engine=engine,
            follow_ups=replace(wired, rooms=NamedRooms()),
            settings=SETTINGS,
        )
        == 0
    )

    venue = await venue_of(engine, session_id)
    assert venue["external_room_id"] is None
    assert venue["meeting_url"] is None


async def test_reminders_qstash_refused_are_reported(
    api_client: httpx.AsyncClient, engine: AsyncEngine, capsys: pytest.CaptureFixture[str]
) -> None:
    """The invite and room succeed, so the session is not listed again: a
    reminder that failed to publish must be named, not counted complete."""
    session_id = await booked(api_client, engine, "cm-noremind")
    await as_loaded(engine, session_id)
    wired, *_ = follow_ups()
    wired = replace(wired, scheduler=FakeScheduler(fails=True))

    assert await run(apply=True, engine=engine, follow_ups=wired, settings=SETTINGS) == 1

    assert f"{session_id}: 0 of 4 reminders scheduled" in capsys.readouterr().out
