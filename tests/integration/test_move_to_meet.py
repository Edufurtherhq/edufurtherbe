"""Moving a Daily session that will not open to Google Meet (decision 392).

`POST /sessions/{id}/move-to-meet` is offered once a party has entry trouble:
it patches a Meet onto the session's calendar event, switches the venue, turns
the presses made in time into attendance, and pushes the other party, who may
be sitting in the Daily room. Once, however many times or by whom it is asked.
"""

from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from tests.integration.helpers.api_attendance import settle
from tests.integration.helpers.api_meeting_provisioning import a_mentor_on, move_start, started
from tests.integration.helpers.api_push_sessions import browser, pushed
from tests.integration.helpers.entry_trouble import door_url, join_url, trouble
from tests.integration.helpers.measured_minutes import StayRecords, measure, measured_of
from tests.integration.helpers.presence_in_room import a_daily_call
from tests.integration.meeting_fakes import FAKE_MEET, FakeCalendar

from app.core.errors import NoEntryTroubleError
from app.infra.db.session_writer import move_to_meet, plan_move_to_meet

pytestmark = [pytest.mark.db, pytest.mark.asyncio, pytest.mark.usefixtures("door")]


def move_url(session: dict[str, Any]) -> str:
    return f"/api/v1/sessions/{session['id']}/move-to-meet"


def calendar_of(client: httpx.AsyncClient) -> FakeCalendar:
    calendar: FakeCalendar = client._transport.app.state.calendar  # type: ignore[attr-defined]
    return calendar


async def venue(engine: AsyncEngine, session_id: str) -> dict[str, Any]:
    async with engine.connect() as conn:
        row = await conn.execute(
            text(
                "SELECT meeting_provider, meeting_url, moved_to_meet_at, moved_to_meet_by, "
                "mentor_id, mentee_id, status FROM sessions WHERE id = :i"
            ),
            {"i": session_id},
        )
        return dict(row.mappings().one())


async def attendance(engine: AsyncEngine, session_id: str) -> dict[str, str]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT role, attendance_status FROM session_participants WHERE session_id = :i"),
            {"i": session_id},
        )
        return {row.role: row.attendance_status for row in rows}


async def stuck(
    client: httpx.AsyncClient, engine: AsyncEngine, tag: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The 20 Dec shape: a Daily call the mentee pressed Join on twice and
    never reached."""
    setup, session, _ = await a_daily_call(client, engine, tag)
    for _ in range(2):
        await client.post(join_url(session), headers=setup["mentee_headers"])
    return setup, session


async def test_a_stuck_party_moves_the_session_to_meet(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    setup, session = await stuck(api_client, db_engine, "move-happy")

    moved = await api_client.post(move_url(session), headers=setup["mentee_headers"])

    assert moved.status_code == 200, moved.text
    assert moved.json()["meeting_url"].startswith(FAKE_MEET)
    # On the event both parties were invited to, under the session's own id,
    # so a repeat is the same Meet.
    assert calendar_of(api_client).conferences == [
        {"external_id": "event-1", "request_id": session["id"]}
    ]
    row = await venue(db_engine, session["id"])
    assert (row["meeting_provider"], row["meeting_url"]) == ("google_meet", FAKE_MEET)
    assert row["moved_to_meet_at"] is not None
    assert row["moved_to_meet_by"] == row["mentee_id"]

    # The read says so, and nothing is stuck on Meet: nothing reports the room.
    shown = await api_client.get(
        f"/api/v1/sessions/{session['id']}", headers=setup["mentor_headers"]
    )
    assert shown.json()["moved_to_meet_at"] is not None
    assert await trouble(api_client, setup, session["id"]) == (None, None)


async def test_after_a_move_the_door_and_join_hand_over_the_meet(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The mentor waiting in the Daily room presses Rejoin and lands on Meet."""
    setup, session = await stuck(api_client, db_engine, "move-door")
    await api_client.post(move_url(session), headers=setup["mentee_headers"])

    joined = await api_client.post(join_url(session), headers=setup["mentor_headers"])
    entered = await api_client.post(door_url(session), headers=setup["mentee_headers"])

    assert joined.json()["meeting_url"].startswith(FAKE_MEET)
    assert entered.json()["meeting_url"].startswith(FAKE_MEET)


async def test_a_second_move_returns_the_same_meet_and_patches_nothing(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Both parties pressing it is one Meet: the mentor's press finds it moved."""
    setup, session = await stuck(api_client, db_engine, "move-twice")
    first = await api_client.post(move_url(session), headers=setup["mentee_headers"])
    before = await venue(db_engine, session["id"])

    second = await api_client.post(move_url(session), headers=setup["mentor_headers"])

    assert second.status_code == 200, second.text
    assert second.json()["meeting_url"].startswith(FAKE_MEET)
    assert first.json()["meeting_url"].startswith(FAKE_MEET)
    assert len(calendar_of(api_client).conferences) == 1
    after = await venue(db_engine, session["id"])
    assert (after["moved_to_meet_at"], after["moved_to_meet_by"]) == (
        before["moved_to_meet_at"],
        before["moved_to_meet_by"],
    )


async def test_two_moves_racing_switch_once_and_push_once(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Both parties pressed it together: each passed the checks before either
    switched. The second finds it switched, so the mover stays the first and
    one push is queued."""
    _, session = await stuck(api_client, db_engine, "move-race")
    row = await venue(db_engine, session["id"])
    sid = UUID(session["id"])
    window = {"opens_before": dt.timedelta(minutes=10), "closes_after": dt.timedelta(0)}
    now = dt.datetime.now(dt.UTC)
    async with async_sessionmaker(db_engine, expire_on_commit=False)() as db:
        first = await plan_move_to_meet(db, sid, row["mentee_id"], now=now, **window)
        second = await plan_move_to_meet(db, sid, row["mentor_id"], now=now, **window)
        await move_to_meet(db, sid, row["mentee_id"], plan=first, link=FAKE_MEET, now=now)
        _, link = await move_to_meet(
            db, sid, row["mentor_id"], plan=second, link=FAKE_MEET, now=now
        )
        await db.commit()

    assert link == FAKE_MEET
    assert (await venue(db_engine, session["id"]))["moved_to_meet_by"] == row["mentee_id"]
    async with db_engine.connect() as conn:
        queued = await conn.scalar(
            text(
                "SELECT count(*) FROM outbox_events "
                "WHERE entity_id = :i AND event_type = 'session_moved_to_meet'"
            ),
            {"i": session["id"]},
        )
    assert queued == 1


async def test_a_session_called_off_while_google_answered_is_not_moved(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The plan's checks ran, then the session was cancelled before the switch:
    refused, so nobody is handed the bare Daily room, and nothing moved."""
    _, session = await stuck(api_client, db_engine, "move-cancelled")
    row = await venue(db_engine, session["id"])
    sid = UUID(session["id"])
    window = {"opens_before": dt.timedelta(minutes=10), "closes_after": dt.timedelta(0)}
    now = dt.datetime.now(dt.UTC)
    async with async_sessionmaker(db_engine, expire_on_commit=False)() as db:
        plan = await plan_move_to_meet(db, sid, row["mentee_id"], now=now, **window)
        await db.execute(
            text("UPDATE sessions SET status = 'cancelled' WHERE id = :i"), {"i": session["id"]}
        )
        with pytest.raises(NoEntryTroubleError):
            await move_to_meet(db, sid, row["mentee_id"], plan=plan, link=FAKE_MEET, now=now)
        await db.commit()

    after = await venue(db_engine, session["id"])
    assert (after["meeting_provider"], after["moved_to_meet_at"]) == ("daily", None)


async def test_arrivals_closing_while_google_answered_moves_nothing(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Planned in time, switched after arrivals closed: settlement may already
    be running, so it is refused and nothing moves."""
    _, session = await stuck(api_client, db_engine, "move-closed-meanwhile")
    row = await venue(db_engine, session["id"])
    sid = UUID(session["id"])
    window = {"opens_before": dt.timedelta(minutes=10), "closes_after": dt.timedelta(0)}
    async with async_sessionmaker(db_engine, expire_on_commit=False)() as db:
        plan = await plan_move_to_meet(
            db, sid, row["mentee_id"], now=dt.datetime.now(dt.UTC), **window
        )
        await db.commit()
        await move_start(db_engine, session["id"], 16)
        with pytest.raises(NoEntryTroubleError):
            await move_to_meet(
                db, sid, row["mentee_id"], plan=plan, link=FAKE_MEET, now=dt.datetime.now(dt.UTC)
            )

    assert (await venue(db_engine, session["id"]))["moved_to_meet_at"] is None


async def test_the_switch_is_scoped_to_the_caller(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Non-negotiable 5: the write names the caller, so a plan replayed for
    somebody who is not a party moves nothing."""
    _, session = await stuck(api_client, db_engine, "move-scoped")
    row = await venue(db_engine, session["id"])
    sid = UUID(session["id"])
    window = {"opens_before": dt.timedelta(minutes=10), "closes_after": dt.timedelta(0)}
    now = dt.datetime.now(dt.UTC)
    async with async_sessionmaker(db_engine, expire_on_commit=False)() as db:
        plan = await plan_move_to_meet(db, sid, row["mentee_id"], now=now, **window)
        with pytest.raises(NoEntryTroubleError):
            await move_to_meet(db, sid, uuid4(), plan=plan, link=FAKE_MEET, now=now)

    assert (await venue(db_engine, session["id"]))["moved_to_meet_at"] is None


async def test_no_press_before_the_move_counts_and_join_on_meet_does(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Owner, 2026-12-21: faking trouble buys nothing. The mentee's presses on
    Daily count for nothing; pressing Join on the Meet is their arrival."""
    setup, session = await stuck(api_client, db_engine, "move-attend")

    await api_client.post(move_url(session), headers=setup["mentee_headers"])

    assert await attendance(db_engine, session["id"]) == {
        "mentor": "pending",
        "mentee": "pending",
    }

    joined = await api_client.post(join_url(session), headers=setup["mentee_headers"])

    assert joined.status_code == 200, joined.text
    assert (await attendance(db_engine, session["id"]))["mentee"] == "attended"


async def test_no_move_once_arrivals_have_closed(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Settlement may run from then, so a move could change nothing: not
    offered, and refused, though the door is still open to them."""
    setup, session = await stuck(api_client, db_engine, "move-late")
    await move_start(db_engine, session["id"], 16)

    assert await trouble(api_client, setup, session["id"]) == (None, None)
    refused = await api_client.post(move_url(session), headers=setup["mentee_headers"])

    assert refused.status_code == 409, refused.text
    assert refused.json()["type"] == "/problems/no-entry-trouble"
    assert calendar_of(api_client).conferences == []
    entered = await api_client.post(door_url(session), headers=setup["mentee_headers"])
    assert entered.status_code == 200, entered.text


async def test_a_moved_session_settles_completed_on_both_presses(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Settled by the presses, as a Meet session is: no Daily sighting needed."""
    setup, session = await stuck(api_client, db_engine, "move-settle")
    await api_client.post(move_url(session), headers=setup["mentee_headers"])
    for headers in (setup["mentee_headers"], setup["mentor_headers"]):
        await api_client.post(join_url(session), headers=headers)
    await move_start(db_engine, session["id"], 30)

    await settle(db_engine)

    assert (await venue(db_engine, session["id"]))["status"] == "completed"


async def test_a_moved_session_is_never_measured_on_daily(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The call happened on Meet, so Daily's records hold none of it: the
    minutes job leaves it to its booked length, as for any Meet session."""
    setup, session = await stuck(api_client, db_engine, "move-minutes")
    await api_client.post(move_url(session), headers=setup["mentee_headers"])
    for headers in (setup["mentee_headers"], setup["mentor_headers"]):
        await api_client.post(join_url(session), headers=headers)
    await move_start(db_engine, session["id"], 90)
    await settle(db_engine)
    records = StayRecords()

    await measure(db_engine, records)

    assert (await venue(db_engine, session["id"]))["status"] == "completed"
    assert records.asked == []
    assert await measured_of(db_engine, session["id"]) is None


async def test_the_other_party_is_pushed_once(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The mentor may be sitting in the Daily room: told to go to Meet. The
    mover is not pushed, and a second move pushes nobody."""
    fake = pushed(api_client)
    setup, session = await stuck(api_client, db_engine, "move-push")
    row = await venue(db_engine, session["id"])
    mentor_browser = await browser(db_engine, row["mentor_id"])
    await browser(db_engine, row["mentee_id"])

    await api_client.post(move_url(session), headers=setup["mentee_headers"])
    await api_client.post(move_url(session), headers=setup["mentor_headers"])

    assert [(endpoint, body["title"], urgency) for endpoint, body, _ttl, urgency in fake.sent] == [
        (mentor_browser, "Your session moved to Google Meet", "high")
    ]
    body = fake.sent[0][1]
    assert body["url"].startswith(f"/sessions/{session['id']}?")
    assert body["type"] == "session_changed"


async def test_no_move_without_entry_trouble(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """One press, a minute ago: Daily may still be connecting."""
    setup, session, _ = await a_daily_call(api_client, db_engine, "move-early")
    await api_client.post(join_url(session), headers=setup["mentee_headers"])

    refused = await api_client.post(move_url(session), headers=setup["mentee_headers"])

    assert refused.status_code == 409, refused.text
    assert refused.json()["type"] == "/problems/no-entry-trouble"
    assert (await venue(db_engine, session["id"]))["meeting_provider"] == "daily"
    assert calendar_of(api_client).conferences == []


async def test_no_move_for_a_session_not_on_daily(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    setup = await a_mentor_on(db_engine, "move-custom", "custom")
    session = await started(db_engine, api_client, setup, minutes_ago=2)
    for _ in range(2):
        await api_client.post(join_url(session), headers=setup["mentee_headers"])

    refused = await api_client.post(move_url(session), headers=setup["mentee_headers"])

    assert refused.status_code == 409, refused.text
    assert refused.json()["type"] == "/problems/no-entry-trouble"


async def test_a_stranger_gets_404(api_client: httpx.AsyncClient, db_engine: AsyncEngine) -> None:
    _, session = await stuck(api_client, db_engine, "move-stranger")
    other = await a_mentor_on(db_engine, "move-stranger-2", "daily")

    refused = await api_client.post(move_url(session), headers=other["mentee_headers"])

    assert refused.status_code == 404, refused.text
    assert (await venue(db_engine, session["id"]))["meeting_provider"] == "daily"


async def test_no_calendar_event_means_no_meet_fallback(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    setup, session = await stuck(api_client, db_engine, "move-no-event")
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE sessions SET external_calendar_event_id = NULL WHERE id = :i"),
            {"i": session["id"]},
        )

    refused = await api_client.post(move_url(session), headers=setup["mentee_headers"])

    assert refused.status_code == 409, refused.text
    assert refused.json()["type"] == "/problems/no-meet-fallback"


async def test_google_refusing_changes_nothing(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    setup, session = await stuck(api_client, db_engine, "move-google-down")
    calendar_of(api_client).refuses = True

    refused = await api_client.post(move_url(session), headers=setup["mentee_headers"])

    assert refused.status_code == 502, refused.text
    row = await venue(db_engine, session["id"])
    assert (row["meeting_provider"], row["moved_to_meet_at"]) == ("daily", None)
    assert await attendance(db_engine, session["id"]) == {
        "mentor": "pending",
        "mentee": "pending",
    }


async def test_no_move_once_the_room_has_closed(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The same window as the door: a session that is over is not moved."""
    setup, session = await stuck(api_client, db_engine, "move-over")
    await move_start(db_engine, session["id"], 24 * 60)

    refused = await api_client.post(move_url(session), headers=setup["mentee_headers"])

    assert refused.status_code == 409, refused.text
    assert calendar_of(api_client).conferences == []
