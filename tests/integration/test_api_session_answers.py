"""The mentor reads what the mentee answered when booking (#269).

`GET /sessions/{id}/answers` is read by the session's mentee, its mentor and
admins, the same three who may download the file behind a file answer
(decision 210). Everyone else gets the 404 a missing session gets.
"""

from __future__ import annotations

import logging
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.helpers.api_booking import (
    a_bookable_offering,
    a_mentee,
    body,
    first_slot,
    key,
)
from tests.integration.helpers.api_session_answers import (
    answers,
    booked_with_answers,
    files_client,  # noqa: F401 - fixtures
)
from tests.integration.helpers.intake_files import (
    an_admin,
    signed_in,
)

pytestmark = [pytest.mark.db, pytest.mark.anyio]


async def test_the_mentor_reads_every_answer_in_form_order(
    files_client: httpx.AsyncClient,  # noqa: F811
    db_engine: AsyncEngine,
) -> None:
    booking = await booked_with_answers(files_client, db_engine, "sa-order")
    prose, choice, cv = booking["questions"]
    ielts, toefl = booking["options"]

    response = await answers(
        files_client, booking["session_id"], await signed_in(db_engine, booking["mentor"])
    )

    assert response.status_code == 200, response.text
    page = response.json()
    assert page["next_cursor"] is None
    assert [a["question_id"] for a in page["data"]] == [str(prose), str(choice), str(cv)]
    text_answer, choice_answer, file_answer = page["data"]
    assert text_answer == {
        "question_id": str(prose),
        "question_text": "Which programme?",
        "question_type": "free_text",
        "retired": False,
        "text": "MSc Public Policy",
        "options": [],
        "file": None,
        # The form is kept at booking: every question listed, each saying
        # whether it was answered and was required (owner, 2026-10-10).
        "answered": True,
        "required": False,
    }
    # The form's order, not the order the mentee picked them in.
    assert choice_answer["options"] == [
        {"id": str(ielts), "text": "IELTS"},
        {"id": str(toefl), "text": "TOEFL"},
    ]
    assert choice_answer["text"] is None and choice_answer["file"] is None
    assert file_answer["question_type"] == "file_upload"
    assert file_answer["file"] == {
        "id": booking["file_id"],
        "filename": "My CV.pdf",
        "content_type": "application/pdf",
        "size": file_answer["file"]["size"],
        "available": True,
    }
    assert file_answer["file"]["size"] > 0


@pytest.mark.parametrize("reader", ["mentee", "admin"])
async def test_the_mentee_and_an_admin_read_them_too(
    files_client: httpx.AsyncClient,  # noqa: F811
    db_engine: AsyncEngine,
    reader: str,
) -> None:
    booking = await booked_with_answers(files_client, db_engine, f"sa-{reader}")
    headers = (
        booking["mentee_headers"] if reader == "mentee" else await an_admin(db_engine, "sa-admin")
    )

    response = await answers(files_client, booking["session_id"], headers)

    assert response.status_code == 200, response.text
    assert len(response.json()["data"]) == 3


async def test_the_file_answer_downloads_for_the_mentor(
    files_client: httpx.AsyncClient,  # noqa: F811
    db_engine: AsyncEngine,
) -> None:
    booking = await booked_with_answers(files_client, db_engine, "sa-dl")
    mentor = await signed_in(db_engine, booking["mentor"])
    file_id = (await answers(files_client, booking["session_id"], mentor)).json()["data"][2][
        "file"
    ]["id"]

    download = await files_client.get(f"/api/v1/intake-files/{file_id}", headers=mentor)

    assert download.status_code == 200


@pytest.mark.parametrize("outsider", ["another_mentor", "stranger"])
async def test_anyone_else_gets_the_404_of_a_missing_session(
    files_client: httpx.AsyncClient,  # noqa: F811
    db_engine: AsyncEngine,
    outsider: str,
) -> None:
    booking = await booked_with_answers(files_client, db_engine, f"sa-404-{outsider}")
    if outsider == "another_mentor":
        other_mentor, _ = await a_bookable_offering(db_engine, "sa-404-other")
        headers = await signed_in(db_engine, other_mentor)
    else:
        _, headers = await a_mentee(db_engine, "sa-404-stranger")

    response = await answers(files_client, booking["session_id"], headers)
    # The file's own reader rule (decision 210) refuses the same people, so the
    # answers and the file behind one never disagree about who may read.
    download = await files_client.get(f"/api/v1/intake-files/{booking['file_id']}", headers=headers)

    assert response.status_code == 404, response.text
    assert booking["file_id"] not in response.text
    assert download.status_code == 404


async def test_a_session_that_does_not_exist_is_404(
    files_client: httpx.AsyncClient,  # noqa: F811
    db_engine: AsyncEngine,
) -> None:
    _, headers = await a_mentee(db_engine, "sa-404-missing")

    missing = await answers(files_client, str(uuid4()), headers)

    assert missing.status_code == 404


async def test_the_type_follows_the_answer_when_the_question_is_switched(
    files_client: httpx.AsyncClient,  # noqa: F811
    db_engine: AsyncEngine,
) -> None:
    booking = await booked_with_answers(files_client, db_engine, "sa-switch")
    prose, _, cv = booking["questions"]
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE session_type_questions SET question_type = CASE id "
                "WHEN :p THEN 'file_upload' ELSE 'free_text' END WHERE id IN (:p, :c)"
            ),
            {"p": prose, "c": cv},
        )

    data = (await answers(files_client, booking["session_id"], booking["mentee_headers"])).json()[
        "data"
    ]

    assert (data[0]["question_type"], data[0]["text"]) == ("free_text", "MSc Public Policy")
    assert data[2]["question_type"] == "file_upload"
    assert data[2]["file"]["id"] == booking["file_id"]


async def test_a_booking_with_no_form_reads_as_an_empty_list(
    files_client: httpx.AsyncClient,  # noqa: F811
    db_engine: AsyncEngine,
) -> None:
    mentor, session_type = await a_bookable_offering(db_engine, "sa-empty")
    _, headers = await a_mentee(db_engine, "sa-empty-mentee")
    payload = body(session_type, await first_slot(files_client, mentor, session_type))
    booked = await files_client.post("/api/v1/sessions", json=payload, headers=headers | key())
    assert booked.status_code == 201, booked.text

    response = await answers(files_client, booked.json()["id"], headers)

    assert response.status_code == 200
    assert response.json() == {"data": [], "next_cursor": None}


async def test_a_retired_question_and_a_removed_file_still_read(
    files_client: httpx.AsyncClient,  # noqa: F811
    db_engine: AsyncEngine,
) -> None:
    booking = await booked_with_answers(files_client, db_engine, "sa-retired")
    prose, _, _ = booking["questions"]
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE session_type_questions SET deleted_at = now() WHERE id = :q"), {"q": prose}
        )
        await conn.execute(
            text("UPDATE intake_files SET deleted_at = now() WHERE id = :f"),
            {"f": booking["file_id"]},
        )

    data = (await answers(files_client, booking["session_id"], booking["mentee_headers"])).json()[
        "data"
    ]

    assert data[0]["retired"] is True
    assert data[0]["text"] == "MSc Public Policy"
    assert data[2]["file"]["available"] is False


async def test_reading_answers_logs_none_of_their_content(
    files_client: httpx.AsyncClient,  # noqa: F811
    db_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    booking = await booked_with_answers(files_client, db_engine, "sa-logs")
    mentor = await signed_in(db_engine, booking["mentor"])

    with caplog.at_level(logging.DEBUG):
        response = await answers(files_client, booking["session_id"], mentor)

    assert response.status_code == 200
    logged = "\n".join(record.getMessage() for record in caplog.records)
    for secret in ("MSc Public Policy", "My CV.pdf", "Which programme?"):
        assert secret not in logged
