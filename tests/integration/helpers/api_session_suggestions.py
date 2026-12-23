"""What `test_api_session_suggestions.py` shares with other test modules."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine


async def offering_of(client: httpx.AsyncClient, booking: dict[str, Any]) -> str:
    read = await client.get(f"/api/v1/sessions/{booking['id']}", headers=booking["mentee"])
    return str(read.json()["session_type_id"])


async def open_slots(client: httpx.AsyncClient, booking: dict[str, Any]) -> list[str]:
    response = await client.get(
        f"/api/v1/users/{booking['mentor_id']}/availability/slots",
        params={"session_type_id": await offering_of(client, booking)},
    )
    return [str(slot["start"]) for slot in response.json()["data"]]


async def another_slot(client: httpx.AsyncClient, booking: dict[str, Any]) -> str:
    """A free time other than the booked one, away from the cancel cutoff."""
    return next(s for s in reversed(await open_slots(client, booking)) if s != booking["starts_at"])


async def end_with_suggestion(
    client: httpx.AsyncClient, booking: dict[str, Any], action: str, at: str, *, by: str = "mentor"
) -> httpx.Response:
    """**No `reason_code`, deliberately**: offering another time is exempt from
    the required reason (`reason_required`), and every test here leans on it."""
    return await client.post(
        f"/api/v1/sessions/{booking['id']}/{action}",
        json={"suggested_starts_at": at, "reason_text": "Clash that day"},
        headers=booking[by],
    )


async def suggestion_of(client: httpx.AsyncClient, booking: dict[str, Any]) -> Any:
    read = await client.get(f"/api/v1/sessions/{booking['id']}", headers=booking["mentee"])
    return read.json()["suggestion"]


async def book(
    client: httpx.AsyncClient, session_type: str, at: str, headers: dict[str, str]
) -> httpx.Response:
    return await client.post(
        "/api/v1/sessions",
        json={"session_type_id": session_type, "starts_at": at},
        headers=headers | {"Idempotency-Key": str(uuid4())},
    )


async def lapse(engine: AsyncEngine, booking: dict[str, Any]) -> None:
    """Move the hold into the past, as the attendance suite moves sessions."""
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE session_suggestions SET held_until = now() - interval '1 minute' "
                "WHERE session_id = :i"
            ),
            {"i": booking["id"]},
        )
