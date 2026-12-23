"""What `test_api_freebusy.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import UUID, uuid4

import httpx
from cryptography.fernet import Fernet
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import token_for
from tests.integration.helpers.api_slots import make_mentee

from app.core.config import Settings
from app.domain.availability import UtcInterval
from app.infra.clients.secrets import seal
from conftest import api_token, bearer, fund

KEY = Fernet.generate_key().decode()


#: Far enough ahead that no notice window reaches it.
DAY = dt.date.today() + dt.timedelta(days=7)


def configured() -> Settings:
    return Settings(
        _env_file=None,
        google_calendar_client_id="cid",
        google_calendar_client_secret="gcs",  # noqa: S106
        calendar_token_key=KEY,
        public_base_url="https://api.example.test",
    )


class FakeGoogle:
    """Stands in for the free/busy call, and records how often it was asked."""

    def __init__(self, busy: tuple[UtcInterval, ...] = (), raises: Exception | None = None) -> None:
        self.busy = busy
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> tuple[UtcInterval, ...]:
        self.calls.append(kwargs)
        if self.raises is not None:
            raise self.raises
        return self.busy


async def connect_calendar(engine: AsyncEngine, mentor: UUID) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO calendar_connections "
                "(user_id, provider, refresh_token_encrypted, status) "
                "VALUES (:u, 'google', :t, 'active')"
            ),
            {"u": mentor, "t": seal("a-refresh-token", key=KEY)},
        )


def slots_url(mentor: UUID, session_type: UUID) -> str:
    return (
        f"/api/v1/users/{mentor}/availability/slots"
        f"?session_type_id={session_type}&start={DAY}&end={DAY + dt.timedelta(days=1)}"
    )


async def read_slots(
    client: httpx.AsyncClient, mentor: UUID, session_type: UUID
) -> list[dt.datetime]:
    response = await client.get(slots_url(mentor, session_type))
    assert response.status_code == 200, response.text
    return [dt.datetime.fromisoformat(slot["start"]) for slot in response.json()["data"]]


async def book_at(
    client: httpx.AsyncClient, session_type: UUID, mentee_auth: UUID, when: dt.datetime
) -> httpx.Response:
    return await client.post(
        "/api/v1/sessions",
        headers=bearer(api_token(mentee_auth)) | {"Idempotency-Key": str(uuid4())},
        json={"session_type_id": str(session_type), "starts_at": when.isoformat()},
    )


async def a_mentee_for(engine: AsyncEngine, tag: str) -> UUID:
    mentee = await make_mentee(engine, tag)
    auth_id = uuid4()
    await token_for(engine, mentee, auth_id=auth_id)
    async with engine.begin() as conn:
        # Booking spends a credit from PR 6 onward.
        await fund(conn, mentee)
    return auth_id
