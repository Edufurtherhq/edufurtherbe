"""What `test_api_reminder_callback.py` shares with other test modules."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
from typing import Any
from uuid import uuid4

import httpx
import jwt
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import (
    add_availability,
    add_session_type,
    make_public_mentor,
    token_for,
)

from app.core.config import Settings
from app.infra.auth.supabase import SupabaseTokenVerifier
from app.infra.db.engine import create_session_factory
from app.main import create_app
from conftest import SECRET, add_user, api_token, bearer, fund_by_auth

BASE = "https://api.example.test"


PATH = "/api/v1/callbacks/reminders"


SIGNING_KEY = "not-a-real-signing-key-for-local-tests"


def believing_client(db_engine: AsyncEngine) -> httpx.AsyncClient:
    """An app configured to believe QStash, which the default fixture is not.

    Built here rather than in `conftest` because every other suite wants the
    opposite: an unconfigured verifier that rejects everything, so no other test
    can accidentally reach a signed endpoint.
    """
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        qstash_current_signing_key=SIGNING_KEY,
        public_base_url=BASE,
    )
    app = create_app(settings)
    app.state.session_factory = create_session_factory(db_engine)
    app.state.token_verifier = SupabaseTokenVerifier(secret=SECRET)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def signed_headers(body: bytes, *, key: str = SIGNING_KEY) -> dict[str, str]:
    now = dt.datetime.now(dt.UTC)
    token = jwt.encode(
        {
            "iss": "Upstash",
            "sub": f"{BASE}{PATH}",
            "exp": int((now + dt.timedelta(minutes=5)).timestamp()),
            "nbf": int(now.timestamp()),
            "body": base64.urlsafe_b64encode(hashlib.sha256(body).digest()).decode(),
        },
        key,
        algorithm="HS256",
    )
    return {"Upstash-Signature": token, "Content-Type": "application/json"}


async def a_pending_request(
    engine: AsyncEngine, client: httpx.AsyncClient, tag: str
) -> dict[str, Any]:
    """A booking on an offering that waits for the mentor."""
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
        await conn.execute(
            text(
                "UPDATE mentor_profiles SET requires_booking_confirmation = true WHERE user_id = :u"
            ),
            {"u": mentor},
        )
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
    return {
        "id": created.json()["id"],
        "mentor": mentor,
        "mentor_headers": bearer(mentor_token),
        "mentee_headers": bearer(api_token(mentee_auth)),
    }


async def fire(client: httpx.AsyncClient, session_id: str, *, kind: str = "t12") -> Any:
    body = json.dumps({"session_id": session_id, "kind": kind}).encode()
    return await client.post(PATH, content=body, headers=signed_headers(body))
