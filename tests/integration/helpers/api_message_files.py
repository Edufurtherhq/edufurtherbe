"""What `test_api_message_files.py` shares with other test modules."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.message_helpers import ROOT, Person

from app.core.config import Settings
from conftest import PDF_BYTES, FakeStorage, build_api_app, client_for
from conftest import storage_for as real_storage_over

BUCKET = "private-files"


UPLOAD = "/api/v1/me/message-files"


@pytest.fixture
def fake() -> FakeStorage:
    return FakeStorage(bucket=BUCKET)


def file_settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, supabase_intake_bucket=BUCKET, **overrides)


async def files_app(
    engine: AsyncEngine, fake: FakeStorage, settings: Settings
) -> AsyncIterator[httpx.AsyncClient]:
    app = build_api_app(engine, None, settings)
    app.state.intake_storage = real_storage_over(fake)
    async with client_for(app) as client:
        yield client


@pytest_asyncio.fixture
async def client(db_engine: AsyncEngine, fake: FakeStorage) -> AsyncIterator[httpx.AsyncClient]:
    async for each in files_app(db_engine, fake, file_settings()):
        yield each


async def upload(
    client: httpx.AsyncClient,
    who: Person,
    payload: bytes = PDF_BYTES,
    name: str = "Essay draft.pdf",
) -> httpx.Response:
    return await client.post(
        UPLOAD, files={"file": (name, payload, "application/octet-stream")}, headers=who.headers
    )


async def uploaded(client: httpx.AsyncClient, who: Person) -> str:
    response = await upload(client, who)
    assert response.status_code == 201, response.text
    return str(response.json()["file_id"])


async def send_file(
    client: httpx.AsyncClient,
    sender: Person,
    to: Person,
    file_id: str,
    *,
    body: str | None = None,
    client_id: UUID | None = None,
) -> httpx.Response:
    payload: dict[str, Any] = {"client_id": str(client_id or uuid4()), "file_id": file_id}
    if body is not None:
        payload["body"] = body
    return await client.post(f"{ROOT}/{to.id}", json=payload, headers=sender.headers)


async def download(client: httpx.AsyncClient, who: Person, file_id: str) -> httpx.Response:
    return await client.get(f"/api/v1/message-files/{file_id}", headers=who.headers)
