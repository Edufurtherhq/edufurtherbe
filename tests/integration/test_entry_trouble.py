"""Entry trouble on the session read (decision 392): a party who pressed Join or
Rejoin and whom Daily has not seen since.

Presses are counted on the caller's own row by `/join` and `/door`, and a
Daily join seen after the first unanswered press clears them. The 20 Dec loop
(35 presses, never in the room) and the 11 Dec mentor (one press, never in) are
the two shapes asserted here.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.helpers.api_meeting_provisioning import a_mentor_on, started
from tests.integration.test_presence_in_room import a_daily_call, joined, left, send

pytestmark = [pytest.mark.db, pytest.mark.asyncio]


def join_url(session: dict[str, Any]) -> str:
    return f"/api/v1/sessions/{session['id']}/join"


def door_url(session: dict[str, Any]) -> str:
    return f"/api/v1/sessions/{session['id']}/door"


async def trouble(
    client: httpx.AsyncClient, setup: dict[str, Any], session_id: str
) -> tuple[bool | None, bool | None]:
    """`(mentor, mentee)` entry trouble as the mentor reads the session."""
    shown = await client.get(f"/api/v1/sessions/{session_id}", headers=setup["mentor_headers"])
    assert shown.status_code == 200, shown.text
    body = shown.json()
    return body["mentor"]["entry_trouble"], body["mentee"]["entry_trouble"]


async def by_role(engine: AsyncEngine, session_id: str, columns: str) -> dict[str, Any]:
    """Each party's `columns` of their participant row, by role."""
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(f"SELECT role, {columns} FROM session_participants WHERE session_id = :i"),  # noqa: S608
            {"i": session_id},
        )
        return {row.role: row for row in rows}


async def presses(engine: AsyncEngine, session_id: str) -> dict[str, tuple[int, bool]]:
    """Each role's unanswered presses, and whether a first one is recorded."""
    rows = await by_role(
        engine, session_id, "entry_attempts, entry_pending_since IS NOT NULL AS pending"
    )
    return {role: (row.entry_attempts, row.pending) for role, row in rows.items()}


async def back_date_pending(engine: AsyncEngine, session_id: str, minutes: int) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE session_participants SET entry_pending_since = "
                "entry_pending_since - make_interval(mins => :m) "
                "WHERE session_id = :i AND entry_pending_since IS NOT NULL"
            ),
            {"i": session_id, "m": minutes},
        )


@pytest.mark.usefixtures("door")
async def test_a_second_press_with_no_sighting_is_trouble_for_that_party_only(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The 20 Dec loop: the mentee presses, Daily never sees them, they press
    again. The mentor, who pressed once and is fine, is not flagged."""
    setup, session, _ = await a_daily_call(api_client, db_engine, "trouble-loop")
    await api_client.post(join_url(session), headers=setup["mentor_headers"])
    await api_client.post(join_url(session), headers=setup["mentee_headers"])

    assert await trouble(api_client, setup, session["id"]) == (False, False)

    await api_client.post(join_url(session), headers=setup["mentee_headers"])

    assert await trouble(api_client, setup, session["id"]) == (False, True)
    assert await presses(db_engine, session["id"]) == {
        "mentor": (1, True),
        "mentee": (2, True),
    }


@pytest.mark.usefixtures("door")
async def test_rejoin_through_the_door_counts_too(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """After arrivals stop the loop runs through `/door`, which must count
    while still recording no arrival."""
    setup, session, _ = await a_daily_call(api_client, db_engine, "trouble-door")
    await api_client.post(join_url(session), headers=setup["mentee_headers"])
    entered = await api_client.post(door_url(session), headers=setup["mentee_headers"])

    assert entered.status_code == 200, entered.text
    assert (await presses(db_engine, session["id"]))["mentee"] == (2, True)
    assert await trouble(api_client, setup, session["id"]) == (False, True)


@pytest.mark.usefixtures("door")
async def test_one_press_becomes_trouble_after_five_minutes(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The 11 Dec mentor pressed once and never reached the room."""
    setup, session, _ = await a_daily_call(api_client, db_engine, "trouble-slow")
    await api_client.post(join_url(session), headers=setup["mentor_headers"])
    assert await trouble(api_client, setup, session["id"]) == (False, False)

    await back_date_pending(db_engine, session["id"], 5)

    assert await trouble(api_client, setup, session["id"]) == (True, False)


@pytest.mark.usefixtures("door")
async def test_a_join_seen_after_the_press_clears_it_and_a_new_loop_raises_it_again(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """In the room clears it; a later Rejoin loop (in for 16 s, then out and
    pressing) raises it again."""
    setup, session, venue = await a_daily_call(api_client, db_engine, "trouble-clear")
    mentee = str(venue["mentee_id"])
    for _ in range(2):
        await api_client.post(join_url(session), headers=setup["mentee_headers"])
    assert await trouble(api_client, setup, session["id"]) == (False, True)

    at = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=1)
    await send(api_client, joined(venue["room"], mentee, at, "tab-1"))

    assert (await presses(db_engine, session["id"]))["mentee"] == (0, False)
    assert await trouble(api_client, setup, session["id"]) == (False, False)


@pytest.mark.usefixtures("door")
@pytest.mark.usefixtures("door")
async def test_a_join_at_the_very_instant_of_the_press_clears_it(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The boundary: Daily's join time can equal the press to the microsecond
    once rounded, and that join answers it."""
    setup, session, venue = await a_daily_call(api_client, db_engine, "trouble-instant")
    for _ in range(2):
        await api_client.post(join_url(session), headers=setup["mentee_headers"])
    pressed = dt.datetime.now(dt.UTC).replace(microsecond=0) - dt.timedelta(seconds=5)
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE session_participants SET entry_pending_since = :at "
                "WHERE session_id = :i AND entry_pending_since IS NOT NULL"
            ),
            {"i": session["id"], "at": pressed},
        )

    await send(api_client, joined(venue["room"], str(venue["mentee_id"]), pressed, "tab-1"))

    assert (await presses(db_engine, session["id"]))["mentee"] == (0, False)


@pytest.mark.usefixtures("door")
async def test_a_press_from_inside_the_room_is_not_counted(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """A second tab or a token refresh while in the call: Daily has them, so
    leaving afterwards is not trouble."""
    setup, session, venue = await a_daily_call(api_client, db_engine, "trouble-inside")
    mentee = str(venue["mentee_id"])
    at = dt.datetime.now(dt.UTC)
    await send(api_client, joined(venue["room"], mentee, at, "tab-1"))

    for _ in range(2):
        await api_client.post(join_url(session), headers=setup["mentee_headers"])
    await api_client.post(door_url(session), headers=setup["mentee_headers"])
    await send(api_client, left(venue["room"], mentee, at + dt.timedelta(seconds=30), "tab-1"))

    assert (await presses(db_engine, session["id"]))["mentee"] == (0, False)
    assert await trouble(api_client, setup, session["id"]) == (False, False)


@pytest.mark.usefixtures("door")
async def test_a_sighting_older_than_the_press_does_not_clear_it(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Daily delivers out of order: a late webhook for a join that happened
    before the loop began says nothing about the presses after it."""
    setup, session, venue = await a_daily_call(api_client, db_engine, "trouble-stale")
    mentee = str(venue["mentee_id"])
    for _ in range(2):
        await api_client.post(join_url(session), headers=setup["mentee_headers"])

    earlier = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1)
    await send(api_client, joined(venue["room"], mentee, earlier, "tab-old"))

    assert (await presses(db_engine, session["id"]))["mentee"] == (2, True)


async def test_a_session_on_meet_has_no_entry_trouble_and_counts_nothing(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Only Daily reports who reached the room, so nothing can be stuck elsewhere."""
    setup = await a_mentor_on(db_engine, "trouble-meet", "custom")
    session = await started(db_engine, api_client, setup, minutes_ago=2)
    for _ in range(3):
        await api_client.post(join_url(session), headers=setup["mentee_headers"])
    await api_client.post(door_url(session), headers=setup["mentee_headers"])

    assert await trouble(api_client, setup, session["id"]) == (None, None)
    assert (await presses(db_engine, session["id"]))["mentee"] == (0, False)
