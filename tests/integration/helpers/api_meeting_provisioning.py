"""What `test_api_meeting_provisioning.py` shares with other test modules."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import (
    add_availability,
    add_session_type,
    make_public_mentor,
    token_for,
)
from tests.integration.meeting_fakes import FakeCalendar, FakeRooms

from conftest import add_user, api_token, bearer, fund_by_auth

CUSTOM_URL = "https://mentor.example.test/room"


async def a_mentor_on(
    engine: AsyncEngine,
    tag: str,
    provider: str | None,
    *,
    confirmation: bool = False,
    mentee_email: str | None = None,
) -> dict[str, Any]:
    """A bookable mentor whose default venue is `provider`, or who has none."""
    mentor = await make_public_mentor(engine, tag)
    session_type = await add_session_type(engine, mentor, duration=60, notice=0)
    for day in range(7):
        await add_availability(engine, mentor, day_of_week=day, start="00:00", end="23:00")
    mentor_token = await token_for(engine, mentor)
    mentee_auth = uuid4()
    async with engine.begin() as conn:
        await add_user(
            conn,
            mentee_email or f"mentee-{tag}@example.test",
            auth_id=mentee_auth,
            first_name="Mo",
            primary_role="mentee",
            timezone="Africa/Lagos",
        )
        # Booking spends a credit from PR 6 onward; this mentee has to be
        # able to pay for the sessions the test makes.
        await fund_by_auth(conn, mentee_auth)
        if confirmation:
            await conn.execute(
                text(
                    "UPDATE mentor_profiles SET requires_booking_confirmation = true "
                    "WHERE user_id = :u"
                ),
                {"u": mentor},
            )
        if provider is not None:
            # The symmetric CHECK refuses `custom` without a URL and refuses a
            # URL on anything else, so the pair moves together.
            await conn.execute(
                text(
                    "INSERT INTO mentor_conferencing_options "
                    "(user_id, provider, is_default, custom_url) "
                    "VALUES (:u, :p, true, :url)"
                ),
                {
                    "u": mentor,
                    "p": provider,
                    "url": CUSTOM_URL if provider == "custom" else None,
                },
            )
    return {
        "mentor": mentor,
        "session_type": session_type,
        "mentee_headers": bearer(api_token(mentee_auth)),
        "mentor_headers": bearer(mentor_token),
    }


async def book(client: httpx.AsyncClient, setup: dict[str, Any]) -> dict[str, Any]:
    slots = await client.get(
        f"/api/v1/users/{setup['mentor']}/availability/slots",
        params={"session_type_id": str(setup["session_type"])},
    )
    created = await client.post(
        "/api/v1/sessions",
        json={
            "session_type_id": str(setup["session_type"]),
            "starts_at": str(slots.json()["data"][-1]["start"]),
        },
        headers=setup["mentee_headers"] | {"Idempotency-Key": str(uuid4())},
    )
    assert created.status_code == 201, created.text
    return dict(created.json())


async def venue_of(engine: AsyncEngine, session_id: str) -> dict[str, Any]:
    async with engine.connect() as conn:
        return dict(
            (
                await conn.execute(
                    text(
                        "SELECT meeting_provider, meeting_url, external_room_id, "
                        "external_calendar_event_id FROM sessions WHERE id = :i"
                    ),
                    {"i": session_id},
                )
            )
            .mappings()
            .one()
        )


@pytest.fixture
def fakes(api_client: httpx.AsyncClient) -> tuple[FakeRooms, FakeCalendar]:
    """Wired onto `app.state`, the way a real adapter would be."""
    rooms, calendar = FakeRooms(), FakeCalendar()
    app = api_client._transport.app  # type: ignore[attr-defined]
    app.state.meeting_rooms = rooms
    app.state.calendar = calendar
    return rooms, calendar


async def move_start(engine: AsyncEngine, session_id: str, minutes_ago: int) -> None:
    """Put a session's start `minutes_ago` minutes in the past (negative: future).

    **The one way this file moves a session in time.** There were two — this
    and a `joinable` that wrote `now() + interval '1 minute'` — and a review
    pointed out they were the same rule twice (non-negotiable #8): the copy that
    later gains clock-skew handling is the one the other does not.
    """
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE sessions SET starts_at = now() - make_interval(mins => :m) WHERE id = :i"),
            {"m": minutes_ago, "i": session_id},
        )


async def started(
    engine: AsyncEngine, client: httpx.AsyncClient, setup: dict[str, Any], minutes_ago: int
) -> dict[str, Any]:
    """A booked, confirmed session whose start was `minutes_ago` minutes ago."""
    session = await book(client, setup)
    await move_start(engine, session["id"], minutes_ago)
    return session


async def pressed_in_time(engine: AsyncEngine, session_id: str) -> None:
    """Both parties pressed Join while arrivals were open, as a party who has
    since dropped would have. After arrivals stop the door admits only them."""
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE session_participants p SET joined_at = s.starts_at "
                "FROM sessions s WHERE s.id = p.session_id AND s.id = :i"
            ),
            {"i": session_id},
        )


async def seen_in_the_room(engine: AsyncEngine, session_id: str) -> None:
    """Daily saw both parties in the room in time (#382), so the session can
    settle `completed`; for a Daily session the press alone no longer counts."""
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE session_participants p SET in_room_at = s.starts_at, "
                "attendance_status = 'attended' "
                "FROM sessions s WHERE s.id = p.session_id AND s.id = :i"
            ),
            {"i": session_id},
        )


async def joinable(
    engine: AsyncEngine, client: httpx.AsyncClient, setup: dict[str, Any]
) -> dict[str, Any]:
    """A booked session starting a minute from now — inside its join window."""
    return await started(engine, client, setup, minutes_ago=-1)
