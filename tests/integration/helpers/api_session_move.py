"""What `test_api_session_move.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import add_question
from tests.integration.helpers.api_booking import a_bookable_offering, a_mentee, body, key
from tests.integration.helpers.api_meeting_provisioning import (  # noqa: F401 - fakes is a fixture
    a_mentor_on,
    fakes,
    venue_of,
)


async def later_slots(client: httpx.AsyncClient, mentor: UUID, session_type: UUID) -> list[str]:
    """Offered starts more than a day away, so neither the cancellation cutoff
    nor the refund window is anywhere near."""
    response = await client.get(
        f"/api/v1/users/{mentor}/availability/slots",
        params={"session_type_id": str(session_type)},
    )
    assert response.status_code == 200, response.text
    floor = dt.datetime.now(dt.UTC) + dt.timedelta(days=1)
    starts = [
        str(s["start"])
        for s in response.json()["data"]
        if dt.datetime.fromisoformat(s["start"]) >= floor
    ]
    assert len(starts) >= 3, "the fixture mentor offers too little to move between"
    return starts


async def a_booking(
    client: httpx.AsyncClient,
    engine: AsyncEngine,
    tag: str,
    *,
    mentor_confirms: bool = False,
    answers: list[dict[str, Any]] | None = None,
    question: bool = False,
) -> dict[str, Any]:
    """A session a mentee booked through the API, and what moving it needs."""
    mentor, session_type = await a_bookable_offering(engine, tag, mentor_confirms=mentor_confirms)
    question_id = None
    if question:
        question_id, _ = await add_question(engine, session_type, "What do you need?")
        answers = [{"question_id": str(question_id), "text": "Help with my essay"}]
    mentee, headers = await a_mentee(engine, tag)
    starts = await later_slots(client, mentor, session_type)
    payload = body(session_type, starts[0])
    if answers is not None:
        payload["answers"] = answers
    booked = await client.post("/api/v1/sessions", json=payload, headers=headers | key())
    assert booked.status_code == 201, booked.text
    return {
        "id": booked.json()["id"],
        "status": booked.json()["status"],
        "mentor": mentor,
        "mentee": mentee,
        "session_type": session_type,
        "headers": headers,
        "starts": starts,
        "question": question_id,
    }


async def move(
    client: httpx.AsyncClient,
    booking: dict[str, Any],
    starts_at: str,
    *,
    headers: dict[str, str] | None = None,
    idempotency: dict[str, str] | None = None,
    **extra: Any,
) -> httpx.Response:
    return await client.post(
        f"/api/v1/sessions/{booking['id']}/move",
        json={"starts_at": starts_at, **extra},
        headers=(headers or booking["headers"]) | (idempotency or key()),
    )
