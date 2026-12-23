"""What `test_booking_answers.py` shares with other test modules."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import httpx
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.conftest import build_api_app, client_for
from tests.integration.helpers.api_booking import (
    a_mentee,
    body,
    first_slot,
    key,
)

from app.core.config import Settings
from app.infra.storage.supabase import SupabaseStorage


async def book(
    client: httpx.AsyncClient,
    engine: AsyncEngine,
    tag: str,
    mentor: UUID,
    session_type: UUID,
    answers: list[dict[str, Any]] | None,
) -> httpx.Response:
    _, headers = await a_mentee(engine, tag)
    payload = body(session_type, await first_slot(client, mentor, session_type))
    if answers is not None:
        payload["answers"] = answers
    return await client.post("/api/v1/sessions", json=payload, headers=headers | key())


@pytest_asyncio.fixture
async def enforcing_client(
    db_engine: AsyncEngine, api_storage: SupabaseStorage | None
) -> AsyncIterator[httpx.AsyncClient]:
    """`api_client`, on an app where required questions are enforced."""
    app = build_api_app(
        db_engine, api_storage, Settings(_env_file=None, require_intake_answers=True)
    )
    async with client_for(app) as client:
        yield client
