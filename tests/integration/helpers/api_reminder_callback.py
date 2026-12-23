"""What `test_api_reminder_callback.py` shares with other test modules."""

from __future__ import annotations

import json
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.helpers.api_response_deadline import a_request
from tests.integration.helpers.qstash import BASE, SIGNING_KEY, qstash_headers

from app.core.config import Settings
from app.infra.auth.supabase import SupabaseTokenVerifier
from app.infra.db.engine import create_session_factory
from app.main import create_app
from conftest import SECRET

PATH = "/api/v1/callbacks/reminders"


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
    return qstash_headers(body, path=PATH, key=key)


async def a_pending_request(
    engine: AsyncEngine, client: httpx.AsyncClient, tag: str
) -> dict[str, Any]:
    """`a_request` waiting for the mentor, under the names these suites read."""
    request = await a_request(engine, client, tag)
    return {
        "id": request["id"],
        "mentor": request["mentor_id"],
        "mentor_headers": request["mentor"],
        "mentee_headers": request["mentee"],
    }


async def fire(client: httpx.AsyncClient, session_id: str, *, kind: str = "t12") -> Any:
    body = json.dumps({"session_id": session_id, "kind": kind}).encode()
    return await client.post(PATH, content=body, headers=signed_headers(body))
