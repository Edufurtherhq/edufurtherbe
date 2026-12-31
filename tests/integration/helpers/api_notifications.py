"""What `test_api_notifications.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID, uuid4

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
from app.infra.db.outbox import drain
from conftest import add_user, api_token, bearer, fund


class Recorder:
    """A sender that says yes and remembers. Stands in for Loops."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def send(self, **kwargs: Any) -> None:
        self.sent.append(kwargs)


async def a_booking(
    engine: AsyncEngine,
    client: httpx.AsyncClient,
    tag: str,
    *,
    confirmation: bool = False,
    before: Callable[[UUID, UUID], Awaitable[None]] | None = None,
    answers: Callable[[UUID], Awaitable[list[dict[str, Any]]]] | None = None,
) -> dict[str, Any]:
    """A booking between a new mentor and mentee. `before(mentor, mentee)` runs
    once both exist and before the booking, for what must precede it;
    `answers(session_type)` sets up its questions and returns the answers sent."""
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
        if confirmation:
            await conn.execute(
                text(
                    "UPDATE mentor_profiles SET requires_booking_confirmation = true "
                    "WHERE user_id = :u"
                ),
                {"u": mentor},
            )
    if before is not None:
        await before(mentor, mentee)
    slots = await client.get(
        f"/api/v1/users/{mentor}/availability/slots",
        params={"session_type_id": str(session_type)},
    )
    created = await client.post(
        "/api/v1/sessions",
        json={
            "session_type_id": str(session_type),
            "starts_at": str(slots.json()["data"][-1]["start"]),
            **({"answers": await answers(session_type)} if answers is not None else {}),
        },
        headers=bearer(api_token(mentee_auth)) | {"Idempotency-Key": str(uuid4())},
    )
    assert created.status_code == 201, created.text
    return {
        "id": created.json()["id"],
        "mentor": mentor,
        "mentee": mentee,
        "mentor_headers": bearer(mentor_token),
        "mentee_headers": bearer(api_token(mentee_auth)),
    }


async def queued(
    engine: AsyncEngine, session_id: str, *, setups: bool = False
) -> list[dict[str, Any]]:
    """What a session queued for people, or with ``setups`` the setups of its
    room, invite and reminders instead (decision 401)."""
    async with engine.connect() as conn:
        rows = (
            (
                await conn.execute(
                    text(
                        "SELECT event_type, destination, status, attempts, payload, error_detail "
                        "FROM outbox_events WHERE entity_id = :i "
                        "AND (destination = 'session_setup') = :setups ORDER BY created_at, id"
                    ),
                    {"i": session_id, "setups": setups},
                )
            )
            .mappings()
            .all()
        )
    return [dict(row) for row in rows]


async def message_types(engine: AsyncEngine, session_id: str) -> list[str]:
    """Which messages a session queued, oldest first."""
    return [str(row["event_type"]) for row in await queued(engine, session_id)]


async def sweep(
    engine: AsyncEngine,
    notifier: Any,
    *,
    settings: Settings | None = None,
    now: dt.datetime | None = None,
) -> dict[str, int]:
    """One run of the outbox drain, committed; what it did, by outcome."""
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        counts = await drain(
            session, notifier=notifier, now=now or dt.datetime.now(dt.UTC), settings=settings
        )
        await session.commit()
    return counts
