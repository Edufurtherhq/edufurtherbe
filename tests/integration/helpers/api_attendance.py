"""What `test_api_attendance.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import uuid4

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from tests.integration.factories import (
    add_availability,
    add_session_type,
    make_public_mentor,
    token_for,
)

from app.core.config import Settings
from app.infra.db.session_writer import settle_attendance
from conftest import add_user, api_token, bearer, default_ladder, fund

#: Settings with every outbound sync off.
QUIET = Settings(_env_file=None)


async def a_confirmed_session(
    engine: AsyncEngine, client: httpx.AsyncClient, tag: str, *, starts_in: dt.timedelta
) -> dict[str, Any]:
    """A confirmed session starting `starts_in` from now.

    Booked through the endpoint that books, then moved: a fixture that inserted
    the row directly could describe a session the product cannot produce, which
    is how an attendance test ends up passing against a state that never occurs.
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

    slots = await client.get(
        f"/api/v1/users/{mentor}/availability/slots",
        params={"session_type_id": str(session_type)},
    )
    created = await client.post(
        "/api/v1/sessions",
        json={
            "session_type_id": str(session_type),
            "starts_at": str(slots.json()["data"][-1]["start"]),
        },
        headers=bearer(api_token(mentee_auth)) | {"Idempotency-Key": str(uuid4())},
    )
    assert created.status_code == 201, created.text
    assert created.json()["status"] == "confirmed"

    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE sessions SET starts_at = now() + :offset WHERE id = :i"),
            {"offset": starts_in, "i": created.json()["id"]},
        )
    return {
        "id": created.json()["id"],
        "mentor": bearer(mentor_token),
        "mentee": bearer(api_token(mentee_auth)),
        "mentor_id": mentor,
        "mentee_id": mentee,
    }


def join_url(session: dict[str, Any]) -> str:
    return f"/api/v1/sessions/{session['id']}/join"


async def settle(engine: AsyncEngine) -> int:
    """Run the sweep the way the script does — its own session, then commit."""
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        settled = await settle_attendance(
            session, now=dt.datetime.now(dt.UTC), ladder=default_ladder(), settings=QUIET
        )
        await session.commit()
    return settled
