"""What `test_api_session_transitions.py` shares with other test modules."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import (
    add_availability,
    add_session_type,
    make_public_mentor,
    token_for,
)

from conftest import add_user, api_token, bearer, fund


async def a_booking(
    engine: AsyncEngine,
    client: httpx.AsyncClient,
    tag: str,
    *,
    confirmed: bool = False,
    entry_point: str | None = None,
) -> dict[str, Any]:
    """A real booking, made through the endpoint that makes them.

    Seeded through the API rather than by raw insert so the fixture cannot
    describe a session the product could not produce — which is how a
    transition test ends up passing against a state that never occurs.
    """
    mentor = await make_public_mentor(engine, tag)
    session_type = await add_session_type(engine, mentor, duration=60, notice=0)
    for day in range(7):
        await add_availability(engine, mentor, day_of_week=day, start="00:00", end="23:00")
    mentor_token = await token_for(engine, mentor)
    mentee_auth = uuid4()
    async with engine.begin() as conn:
        mentee = await add_user(
            conn,
            f"mentee-{tag}@example.test",
            auth_id=mentee_auth,
            first_name="Mo",
            primary_role="mentee",
            timezone="Africa/Lagos",
        )
        # Booking spends a credit from PR 6 onward, so a test mentee has to
        # be able to pay for the sessions the test makes.
        await fund(conn, mentee)
        if not confirmed:
            await conn.execute(
                text(
                    "UPDATE mentor_profiles SET requires_booking_confirmation = true "
                    "WHERE user_id = :u"
                ),
                {"u": mentor},
            )

    slots = await client.get(
        f"/api/v1/users/{mentor}/availability/slots",
        params={"session_type_id": str(session_type)},
    )
    # **The last slot in the window, not the first.** Cancelling is refused
    # within ten minutes of the start, and `notice=0` puts the first slot
    # minutes away — a fixture built on it would fail the cutoff for a reason
    # the test is not about.
    starts_at = str(slots.json()["data"][-1]["start"])
    created = await client.post(
        "/api/v1/sessions",
        json={
            "session_type_id": str(session_type),
            "starts_at": starts_at,
            **({"entry_point": entry_point} if entry_point is not None else {}),
        },
        headers=bearer(api_token(mentee_auth)) | {"Idempotency-Key": str(uuid4())},
    )
    assert created.status_code == 201, created.text
    assert created.json()["status"] == ("confirmed" if confirmed else "pending_mentor_approval")
    return {
        "id": created.json()["id"],
        "mentor": bearer(mentor_token),
        "mentee": bearer(api_token(mentee_auth)),
        "mentor_id": mentor,
        "mentee_id": mentee,
        "starts_at": starts_at,
    }


def url(session: dict[str, Any], action: str) -> str:
    return f"/api/v1/sessions/{session['id']}/{action}"
