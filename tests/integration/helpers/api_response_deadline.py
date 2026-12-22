"""What `test_api_response_deadline.py` shares with other test modules."""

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

from app.infra.db.session_writer import expire_requests
from conftest import add_user, api_token, bearer, fund_by_auth


async def a_request(
    engine: AsyncEngine, client: httpx.AsyncClient, tag: str, *, confirmation: bool = True
) -> dict[str, Any]:
    """A booking on an offering that does — or does not — await an answer."""
    mentor = await make_public_mentor(engine, tag)
    session_type = await add_session_type(engine, mentor, duration=60, notice=0)
    for day in range(7):
        await add_availability(engine, mentor, day_of_week=day, start="00:00", end="23:00")
    mentor_token = await token_for(engine, mentor)
    mentee_auth = uuid4()
    async with engine.begin() as conn:
        await add_user(
            conn,
            f"mentee-{tag}@example.test",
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

    slots = await client.get(
        f"/api/v1/users/{mentor}/availability/slots",
        params={"session_type_id": str(session_type)},
    )
    starts_at = str(slots.json()["data"][-1]["start"])
    created = await client.post(
        "/api/v1/sessions",
        json={"session_type_id": str(session_type), "starts_at": starts_at},
        headers=bearer(api_token(mentee_auth)) | {"Idempotency-Key": str(uuid4())},
    )
    assert created.status_code == 201, created.text
    return {
        "id": created.json()["id"],
        "body": created.json(),
        "mentor": bearer(mentor_token),
        "mentee": bearer(api_token(mentee_auth)),
        "mentor_id": mentor,
        "session_type_id": session_type,
        "starts_at": starts_at,
    }


async def sweep(engine: AsyncEngine) -> int:
    """Run the producer the way the script does — its own session, then commit."""
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        expired = await expire_requests(session, now=dt.datetime.now(dt.UTC))
        await session.commit()
    return expired


async def status_of(engine: AsyncEngine, session_id: str) -> str:
    async with engine.connect() as conn:
        return str(
            (
                await conn.execute(
                    text("SELECT status FROM sessions WHERE id = :i"), {"i": session_id}
                )
            ).scalar_one()
        )


async def make_overdue(engine: AsyncEngine, session_id: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE sessions SET respond_by = now() - interval '1 minute' WHERE id = :i"),
            {"i": session_id},
        )
