"""What `test_api_booking.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import (
    add_availability,
    add_session_type,
    make_public_mentor,
)

from conftest import (
    add_user,
    api_token,
    bearer,
    finish_onboarding,
    fund,
)

URL = "/api/v1/sessions"


async def a_mentee(
    engine: AsyncEngine, tag: str, *, funded: bool = True
) -> tuple[UUID, dict[str, str]]:
    """A mentee and the headers that authenticate them. `funded=False` for a
    test that writes its own lots: onboarded, holding none.

    No mentor profile, deliberately: booking is what any signed-in user may do,
    and a test whose mentee happened to be a mentor would pass while a plain
    mentee was refused.
    """
    auth_id = uuid4()
    async with engine.begin() as conn:
        mentee = await add_user(
            conn,
            f"mentee-{tag}@example.test",
            auth_id=auth_id,
            first_name="Mo",
            primary_role="mentee",
            timezone="Africa/Lagos",
        )
        # Booking spends a credit from PR 6 onward, so a test mentee has to
        # be able to pay for the sessions the test makes.
        if funded:
            await fund(conn, mentee)
        else:
            await finish_onboarding(conn, mentee)
    return mentee, bearer(api_token(auth_id))


async def a_bookable_offering(
    engine: AsyncEngine,
    tag: str,
    *,
    confirmation: bool | None = None,
    mentor_confirms: bool = False,
) -> tuple[UUID, UUID]:
    """A public mentor with hours on every weekday and one offering.

    All seven days, for the reason the whole slot suite seeds all seven: a test
    that depends on which day it runs on is a test that fails on a Tuesday
    (#99). `notice=0` so the first free slot is minutes away rather than a day.
    """
    mentor = await make_public_mentor(engine, tag)
    session_type = await add_session_type(engine, mentor, duration=60, notice=0)
    for day in range(7):
        await add_availability(engine, mentor, day_of_week=day, start="00:00", end="23:00")
    async with engine.begin() as conn:
        if mentor_confirms:
            await conn.execute(
                text(
                    "UPDATE mentor_profiles SET requires_booking_confirmation = true "
                    "WHERE user_id = :u"
                ),
                {"u": mentor},
            )
        if confirmation is not None:
            await conn.execute(
                text(
                    "UPDATE session_type_booking_configs "
                    "SET requires_booking_confirmation = :c WHERE session_type_id = :t"
                ),
                {"c": confirmation, "t": session_type},
            )
    return mentor, session_type


#: How far ahead a slot must start for a test to book it. With `notice=0` the
#: first slot can be seconds away, read just before a boundary and booked just
#: after it, which is a 422 for a time already past (#542's CI, 15:00:03 UTC).
BOOKING_LEEWAY = dt.timedelta(minutes=2)


async def first_slot(client: httpx.AsyncClient, mentor: UUID, session_type: UUID) -> str:
    """The next instant the public endpoint offers that is still bookable by the
    time the test books it, exactly as the endpoint words it."""
    response = await client.get(
        f"/api/v1/users/{mentor}/availability/slots",
        params={"session_type_id": str(session_type)},
    )
    assert response.status_code == 200, response.text
    slots = response.json()["data"]
    assert slots, "the fixture mentor offers nothing, so nothing here tests booking"
    soonest = dt.datetime.now(dt.UTC) + BOOKING_LEEWAY
    later = [s for s in slots if dt.datetime.fromisoformat(s["start"]) >= soonest]
    assert later, "every slot offered starts within the booking leeway"
    return str(later[0]["start"])


def body(session_type: UUID, starts_at: str, **overrides: Any) -> dict[str, Any]:
    return {
        "session_type_id": str(session_type),
        "starts_at": starts_at,
        "topic": "Personal statement",
    } | overrides


def key(value: str = "") -> dict[str, str]:
    return {"Idempotency-Key": value or str(uuid4())}
