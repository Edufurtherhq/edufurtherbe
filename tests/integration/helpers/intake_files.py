"""What `test_intake_files.py` shares with other test modules."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import add_question, token_for
from tests.integration.helpers.api_booking import (
    a_bookable_offering,
    a_mentee,
    body,
    first_slot,
    key,
)
from tests.integration.helpers.booking_answers import (  # noqa: F401 - enforcing_client is a fixture
    enforcing_client,
)

from app.core.config import Settings
from conftest import (
    PDF_BYTES,
    FakeStorage,
    bearer,
    build_api_app,
    client_for,
    grant_admin,
    storage_for,
)

BUCKET = "intake-files"


UPLOAD = "/api/v1/me/intake-files"


def intake_settings(bucket: str = BUCKET, **overrides: Any) -> Settings:
    return Settings(_env_file=None, supabase_intake_bucket=bucket, **overrides)


async def intake_client(
    engine: AsyncEngine, fake: FakeStorage, settings: Settings
) -> AsyncIterator[httpx.AsyncClient]:
    app = build_api_app(engine, None, settings)
    app.state.intake_storage = storage_for(fake)
    async with client_for(app) as client:
        yield client


def pdf(name: str = "My CV.pdf", payload: bytes = PDF_BYTES) -> dict[str, Any]:
    return {"file": (name, payload, "application/octet-stream")}


async def upload(
    client: httpx.AsyncClient, headers: dict[str, str], **kwargs: Any
) -> httpx.Response:
    return await client.post(UPLOAD, files=pdf(**kwargs), headers=headers)


async def file_row(engine: AsyncEngine, file_id: str) -> dict[str, Any] | None:
    async with engine.connect() as conn:
        row = (
            await conn.execute(text("SELECT * FROM intake_files WHERE id = :i"), {"i": file_id})
        ).first()
        return dict(row._mapping) if row else None


async def signed_in(engine: AsyncEngine, user: UUID) -> dict[str, str]:
    """Headers for an existing user, giving them an identity if they had none."""
    return bearer(await token_for(engine, user))


async def an_admin(engine: AsyncEngine, tag: str) -> dict[str, str]:
    user, headers = await a_mentee(engine, f"admin-{tag}")
    async with engine.begin() as conn:
        await grant_admin(conn, user, "limited_access")
    return headers


async def booking_with_file(
    engine: AsyncEngine,
    tag: str,
    *,
    required: bool = True,
) -> tuple[UUID, UUID, UUID, dict[str, str]]:
    """A mentor whose offering asks for a CV, and a mentee holding one upload."""
    mentor, session_type = await a_bookable_offering(engine, tag)
    question, _ = await add_question(
        engine, session_type, "Your CV", question_type="file_upload", required=required
    )
    _, headers = await a_mentee(engine, f"{tag}-mentee")
    return mentor, session_type, question, headers


async def book(
    client: httpx.AsyncClient,
    mentor: UUID,
    session_type: UUID,
    headers: dict[str, str],
    answers: list[dict[str, Any]],
) -> httpx.Response:
    payload = body(session_type, await first_slot(client, mentor, session_type))
    return await client.post(
        "/api/v1/sessions", json=payload | {"answers": answers}, headers=headers | key()
    )


async def a_linked_file(
    client: httpx.AsyncClient, engine: AsyncEngine, tag: str
) -> tuple[str, UUID, dict[str, str]]:
    mentor, session_type, question, headers = await booking_with_file(engine, tag)
    file_id = (await upload(client, headers, name="CV;final.pdf")).json()["file_id"]
    booked = await book(
        client, mentor, session_type, headers, [{"question_id": str(question), "file_id": file_id}]
    )
    assert booked.status_code == 201, booked.text
    return file_id, mentor, headers
