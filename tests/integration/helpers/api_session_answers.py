"""What `test_api_session_answers.py` shares with other test modules."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import add_question
from tests.integration.helpers.api_booking import (
    a_bookable_offering,
    a_mentee,
    body,
    first_slot,
    key,
)
from tests.integration.helpers.intake_files import (
    BUCKET,
    intake_client,
    intake_settings,
    upload,
)

from conftest import FakeStorage


@pytest_asyncio.fixture
async def files_client(db_engine: AsyncEngine) -> AsyncIterator[httpx.AsyncClient]:
    """An app whose intake bucket is an in-memory fake, so uploads work."""
    async for client in intake_client(db_engine, FakeStorage(bucket=BUCKET), intake_settings()):
        yield client


async def booked_with_answers(
    client: httpx.AsyncClient, engine: AsyncEngine, tag: str
) -> dict[str, Any]:
    """A booking that answered a text, a choice and a file question."""
    mentor, session_type = await a_bookable_offering(engine, tag)
    prose, _ = await add_question(engine, session_type, "Which programme?", order=0)
    choice, (ielts, toefl, _gre) = await add_question(
        engine,
        session_type,
        "Which tests?",
        question_type="multi_choice",
        allows_multiple=True,
        options=("IELTS", "TOEFL", "GRE"),
        order=1,
    )
    cv, _ = await add_question(
        engine, session_type, "Your CV", question_type="file_upload", order=2
    )
    mentee, headers = await a_mentee(engine, f"{tag}-mentee")
    file_id = (await upload(client, headers, name="My CV.pdf")).json()["file_id"]
    payload = body(session_type, await first_slot(client, mentor, session_type))
    payload["answers"] = [
        {"question_id": str(cv), "file_id": file_id},
        {"question_id": str(choice), "option_ids": [str(toefl), str(ielts)]},
        {"question_id": str(prose), "text": "MSc Public Policy"},
    ]
    booked = await client.post("/api/v1/sessions", json=payload, headers=headers | key())
    assert booked.status_code == 201, booked.text
    return {
        "session_id": booked.json()["id"],
        "mentor": mentor,
        "mentee": mentee,
        "mentee_headers": headers,
        "questions": (prose, choice, cv),
        "options": (ielts, toefl),
        "file_id": file_id,
    }


async def answers(client: httpx.AsyncClient, session_id: str, headers: dict[str, str]) -> Any:
    return await client.get(f"/api/v1/sessions/{session_id}/answers", headers=headers)
