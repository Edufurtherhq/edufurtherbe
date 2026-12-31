"""A mentee uploads a file, answers a `file_upload` question with it, and the
three people who may read it can download it.

Owner decisions, 2026-09-27: PDF and Word only, decided from the bytes; 5 MB by
default, configurable; readable by the uploader, the session's mentor and
admins, and nobody else (404); retention configurable, empty meaning forever;
uploaded to the API and downloaded through it, never a signed URL.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.helpers.api_booking import (
    a_bookable_offering,
    a_mentee,
)
from tests.integration.helpers.booking_answers import (  # noqa: F401 - enforcing_client is a fixture
    enforcing_client,
)
from tests.integration.helpers.intake_files import (
    BUCKET,
    UPLOAD,
    a_linked_file,
    an_admin,
    book,
    booking_with_file,
    file_row,
    intake_client,
    intake_settings,
    pdf,
    signed_in,
    upload,
)

from app.api.deps import PRIVATE_NO_STORE
from app.core.config import Settings
from app.domain.enums import IntakeFileType
from app.infra.db.engine import create_session_factory
from app.infra.db.intake_file_store import sweep_intake_files
from app.infra.storage.supabase import SupabaseStorage
from conftest import (
    PDF_BYTES,
    PROBLEM_JSON,
    FakeStorage,
    docx_bytes,
    storage_for,
)

pytestmark = [pytest.mark.db, pytest.mark.anyio]


@pytest.fixture
def intake_fake() -> FakeStorage:
    return FakeStorage(bucket=BUCKET)


@pytest_asyncio.fixture
async def files_client(
    db_engine: AsyncEngine, intake_fake: FakeStorage
) -> AsyncIterator[httpx.AsyncClient]:
    async for client in intake_client(db_engine, intake_fake, intake_settings()):
        yield client


# --------------------------------------------------------------------------
# Upload
# --------------------------------------------------------------------------


async def test_a_pdf_is_stored_privately_and_described(
    files_client: httpx.AsyncClient, db_engine: AsyncEngine, intake_fake: FakeStorage
) -> None:
    mentee, headers = await a_mentee(db_engine, "file-pdf")

    response = await upload(files_client, headers, name="../../My CV.pdf")

    assert response.status_code == 201, response.text
    data = response.json()
    assert response.headers["location"] == f"/api/v1/intake-files/{data['file_id']}"
    assert data == {
        "file_id": data["file_id"],
        "filename": "My CV.pdf",
        "size": len(PDF_BYTES),
        "content_type": "application/pdf",
    }
    row = await file_row(db_engine, data["file_id"])
    assert row is not None
    assert row["uploader_id"] == mentee
    assert row["session_id"] is None
    # Ids only: the uploader's, then a random object name — never the filename.
    uploader_part, object_part = row["storage_key"].split("/")
    assert uploader_part == str(mentee)
    assert UUID(object_part)
    assert intake_fake.objects[row["storage_key"]] == (PDF_BYTES, "application/pdf")


async def test_a_word_document_is_accepted_by_its_content(
    files_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    _, headers = await a_mentee(db_engine, "file-docx")

    response = await upload(files_client, headers, name="essay.pdf", payload=docx_bytes())

    assert response.status_code == 201, response.text
    assert response.json()["content_type"] == IntakeFileType.DOCX.value
    assert response.json()["filename"] == "essay.pdf.docx"


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(b"just some text", id="text"),
        pytest.param(
            docx_bytes(main="application/vnd.ms-word.document.macroEnabled.main+xml"), id="docm"
        ),
    ],
)
async def test_anything_but_pdf_or_word_is_refused(
    files_client: httpx.AsyncClient,
    db_engine: AsyncEngine,
    intake_fake: FakeStorage,
    payload: bytes,
) -> None:
    _, headers = await a_mentee(db_engine, f"file-bad-{len(payload)}")

    response = await upload(files_client, headers, name="cv.pdf", payload=payload)

    assert response.status_code == 422, response.text
    assert response.headers["content-type"] == PROBLEM_JSON
    assert [e["pointer"] for e in response.json()["errors"]] == ["/file"]
    # The shared check's type (decision 302): status and errors as before.
    assert response.json()["type"] == "/problems/file-type-not-allowed"
    assert intake_fake.uploads == []


async def test_a_file_over_the_configured_limit_is_refused(
    db_engine: AsyncEngine, intake_fake: FakeStorage
) -> None:
    _, headers = await a_mentee(db_engine, "file-big")
    settings = intake_settings(intake_file_max_bytes=len(PDF_BYTES))
    async for client in intake_client(db_engine, intake_fake, settings):
        exact = await upload(client, headers)
        over = await upload(client, headers, payload=PDF_BYTES + b" ")

    assert exact.status_code == 201, exact.text
    assert over.status_code == 422
    assert [e["pointer"] for e in over.json()["errors"]] == ["/file"]
    assert over.json()["type"] == "/problems/file-too-large"
    assert len(intake_fake.uploads) == 1


@pytest.mark.parametrize(
    ("upload_fails", "delete_fails", "kept"),
    [
        pytest.param(True, None, 0, id="refused"),
        pytest.param("lost", None, 0, id="stored, unanswered"),
        pytest.param(True, "status", 1, id="left for the sweep"),
    ],
)
async def test_a_failed_upload_leaves_nothing_unaccounted_for(
    files_client: httpx.AsyncClient,
    db_engine: AsyncEngine,
    intake_fake: FakeStorage,
    upload_fails: bool | str,
    delete_fails: str | None,
    kept: int,
) -> None:
    """The object may have been written all the same, so its row goes only once
    the object has."""
    mentee, headers = await a_mentee(db_engine, "file-failed")
    intake_fake.upload_fails = upload_fails
    intake_fake.delete_fails = delete_fails

    try:
        assert (await upload(files_client, headers)).status_code >= 500
    except httpx.ReadTimeout:
        assert upload_fails == "lost"
    async with db_engine.connect() as conn:
        rows = await conn.scalar(
            text("SELECT count(*) FROM intake_files WHERE uploader_id = :u"), {"u": mentee}
        )
    assert rows == kept
    assert len(intake_fake.deletes) >= 1


async def test_an_unconfigured_bucket_refuses_as_misconfigured(
    db_engine: AsyncEngine, intake_fake: FakeStorage
) -> None:
    _, headers = await a_mentee(db_engine, "file-nobucket")
    async for client in intake_client(db_engine, intake_fake, Settings(_env_file=None)):
        response = await upload(client, headers)

    assert response.status_code == 500
    assert response.json()["detail"] == "The service is misconfigured."
    assert intake_fake.uploads == []


async def test_an_upload_needs_a_token(files_client: httpx.AsyncClient) -> None:
    response = await files_client.post(UPLOAD, files=pdf())
    assert response.status_code == 401


async def test_pending_uploads_are_bounded_per_person(
    files_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    from app.domain.intake_files import MAX_PENDING_UPLOADS

    _, headers = await a_mentee(db_engine, "file-many")
    for _ in range(MAX_PENDING_UPLOADS):
        assert (await upload(files_client, headers)).status_code == 201

    response = await upload(files_client, headers)

    assert response.status_code == 409, response.text
    assert response.json()["type"] == "/problems/pending-upload-limit-reached"
    assert response.json()["limit"] == MAX_PENDING_UPLOADS


# --------------------------------------------------------------------------
# Answering with it
# --------------------------------------------------------------------------


async def test_a_file_answers_the_question_and_is_linked_to_the_booking(
    files_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor, session_type, question, headers = await booking_with_file(db_engine, "file-answer")
    file_id = (await upload(files_client, headers)).json()["file_id"]

    response = await book(
        files_client,
        mentor,
        session_type,
        headers,
        [{"question_id": str(question), "file_id": file_id}],
    )

    assert response.status_code == 201, response.text
    row = await file_row(db_engine, file_id)
    assert row is not None
    assert str(row["session_id"]) == response.json()["id"]
    async with db_engine.connect() as conn:
        stored = (
            await conn.execute(
                text("SELECT file_storage_key FROM intake_answers WHERE question_id = :q"),
                {"q": question},
            )
        ).scalar_one()
    assert stored == row["storage_key"]


async def test_a_required_file_question_blocks_a_booking_without_one(
    enforcing_client: httpx.AsyncClient,  # noqa: F811 - the imported fixture
    db_engine: AsyncEngine,
) -> None:
    """Where required answers are enforced (#283), a file question is one."""
    mentor, session_type, _, headers = await booking_with_file(db_engine, "file-required")

    response = await book(enforcing_client, mentor, session_type, headers, [])

    assert response.status_code == 422, response.text
    assert [e["pointer"] for e in response.json()["errors"]] == ["/answers"]


async def test_somebody_elses_file_is_refused(
    files_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor, session_type, question, headers = await booking_with_file(db_engine, "file-theirs")
    _, other = await a_mentee(db_engine, "file-theirs-other")
    theirs = (await upload(files_client, other)).json()["file_id"]

    response = await book(
        files_client,
        mentor,
        session_type,
        headers,
        [{"question_id": str(question), "file_id": theirs}],
    )

    assert response.status_code == 422
    assert response.json()["errors"][0]["pointer"] == "/answers/0/file_id"
    assert (await file_row(db_engine, theirs) or {})["session_id"] is None


async def test_a_file_already_used_cannot_answer_a_second_booking(
    files_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor, session_type, question, headers = await booking_with_file(
        db_engine, "file-reuse", required=False
    )
    file_id = (await upload(files_client, headers)).json()["file_id"]
    answer = [{"question_id": str(question), "file_id": file_id}]
    first = await book(files_client, mentor, session_type, headers, answer)
    assert first.status_code == 201, first.text

    second = await book(files_client, mentor, session_type, headers, answer)

    assert second.status_code == 422
    assert second.json()["errors"][0]["pointer"] == "/answers/0/file_id"


# --------------------------------------------------------------------------
# Download
# --------------------------------------------------------------------------


async def test_the_three_readers_download_it_as_an_attachment(
    files_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    file_id, mentor, mentee_headers = await a_linked_file(files_client, db_engine, "dl-ok")
    readers = {
        "uploader": mentee_headers,
        "mentor": await signed_in(db_engine, mentor),
        "admin": await an_admin(db_engine, "dl-ok"),
    }

    for who, headers in readers.items():
        response = await files_client.get(f"/api/v1/intake-files/{file_id}", headers=headers)
        assert response.status_code == 200, (who, response.text)
        assert response.content == PDF_BYTES
        assert response.headers["content-type"] == "application/pdf"
        assert response.headers["content-disposition"] == (
            "attachment; filename=\"CV_final.pdf\"; filename*=UTF-8''CV%3Bfinal.pdf"
        )
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["cache-control"] == PRIVATE_NO_STORE


async def test_anyone_else_gets_404(
    files_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    file_id, _, _ = await a_linked_file(files_client, db_engine, "dl-other")
    _, stranger = await a_mentee(db_engine, "dl-other-stranger")
    other_mentor, _ = await a_bookable_offering(db_engine, "dl-other-mentor")

    for headers in (stranger, await signed_in(db_engine, other_mentor)):
        response = await files_client.get(f"/api/v1/intake-files/{file_id}", headers=headers)
        assert response.status_code == 404
    assert (
        await files_client.get(f"/api/v1/intake-files/{uuid4()}", headers=stranger)
    ).status_code == 404
    assert (await files_client.get(f"/api/v1/intake-files/{file_id}")).status_code == 401


async def test_a_deleted_uploaders_file_is_gone_at_once(
    files_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Not at the next daily sweep: a deleted account's uploads vanish with it."""
    file_id, mentor, _ = await a_linked_file(files_client, db_engine, "dl-deleted")
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE users SET deleted_at = now() "
                "WHERE id = (SELECT uploader_id FROM intake_files WHERE id = :f)"
            ),
            {"f": file_id},
        )

    for headers in (await signed_in(db_engine, mentor), await an_admin(db_engine, "dl-deleted")):
        response = await files_client.get(f"/api/v1/intake-files/{file_id}", headers=headers)
        assert response.status_code == 404


async def test_a_mentor_cannot_read_an_upload_not_yet_booked_with_them(
    files_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor, _, _, headers = await booking_with_file(db_engine, "dl-unlinked")
    file_id = (await upload(files_client, headers)).json()["file_id"]

    as_mentor = await files_client.get(
        f"/api/v1/intake-files/{file_id}", headers=await signed_in(db_engine, mentor)
    )
    as_uploader = await files_client.get(f"/api/v1/intake-files/{file_id}", headers=headers)

    assert as_mentor.status_code == 404
    assert as_uploader.status_code == 200


# --------------------------------------------------------------------------
# The sweep
# --------------------------------------------------------------------------


async def age(engine: AsyncEngine, file_id: str, **delta: float) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE intake_files SET created_at = now() - CAST(:d AS interval) WHERE id = :i"),
            {"d": dt.timedelta(**delta), "i": file_id},
        )


async def sweep(
    engine: AsyncEngine, fake: FakeStorage, *, retention_days: int | None, dry_run: bool = False
) -> dict[str, int]:
    async with create_session_factory(engine)() as session:
        return await sweep_intake_files(
            session,
            storage_for(fake),
            now=dt.datetime.now(dt.UTC),
            retention_days=retention_days,
            unused_hours=24,
            dry_run=dry_run,
        )


async def test_an_abandoned_upload_is_deleted_and_a_fresh_one_kept(
    files_client: httpx.AsyncClient, db_engine: AsyncEngine, intake_fake: FakeStorage
) -> None:
    _, headers = await a_mentee(db_engine, "sweep-unused")
    old = (await upload(files_client, headers)).json()["file_id"]
    fresh = (await upload(files_client, headers)).json()["file_id"]
    await age(db_engine, old, hours=25)
    old_key = (await file_row(db_engine, old) or {})["storage_key"]

    dry = await sweep(db_engine, intake_fake, retention_days=None, dry_run=True)
    assert dry["unused"] == 1
    assert await file_row(db_engine, old) is not None
    assert old_key in intake_fake.objects

    counts = await sweep(db_engine, intake_fake, retention_days=None)

    assert counts["unused"] == 1
    assert await file_row(db_engine, old) is None
    assert old_key not in intake_fake.objects
    assert await file_row(db_engine, fresh) is not None


async def test_retention_removes_the_object_and_keeps_the_answer(
    files_client: httpx.AsyncClient, db_engine: AsyncEngine, intake_fake: FakeStorage
) -> None:
    file_id, _, headers = await a_linked_file(files_client, db_engine, "sweep-kept")
    await age(db_engine, file_id, days=31)
    key_ = (await file_row(db_engine, file_id) or {})["storage_key"]

    kept = await sweep(db_engine, intake_fake, retention_days=None)
    assert kept["expired"] == 0
    assert key_ in intake_fake.objects
    not_yet = await sweep(db_engine, intake_fake, retention_days=32)
    assert not_yet["expired"] == 0

    counts = await sweep(db_engine, intake_fake, retention_days=30)

    assert counts["expired"] == 1
    assert key_ not in intake_fake.objects
    row = await file_row(db_engine, file_id)
    assert row is not None
    assert row["deleted_at"] is not None
    assert row["purged_at"] is not None
    async with db_engine.connect() as conn:
        answers = (
            await conn.execute(
                text("SELECT count(*) FROM intake_answers WHERE file_storage_key = :k"),
                {"k": key_},
            )
        ).scalar_one()
    assert answers == 1
    gone = await files_client.get(f"/api/v1/intake-files/{file_id}", headers=headers)
    assert gone.status_code == 404
    assert (await sweep(db_engine, intake_fake, retention_days=30))["expired"] == 0


async def delete_account(engine: AsyncEngine, user_id: Any) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE users SET deleted_at = now() WHERE id = :u"), {"u": user_id}
        )


async def test_an_upload_that_may_still_arrive_keeps_its_row(
    files_client: httpx.AsyncClient,
    db_engine: AsyncEngine,
    intake_fake: FakeStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No answer, and nothing there to delete yet: the sweep looks later, even
    for an account deleted meanwhile."""
    mentee, headers = await a_mentee(db_engine, "file-late")

    def unanswered(*_: Any) -> str:
        raise httpx.ReadTimeout("storage did not answer")

    monkeypatch.setattr(SupabaseStorage, "upload", unanswered)
    with pytest.raises(httpx.ReadTimeout):
        await upload(files_client, headers)
    await delete_account(db_engine, mentee)

    assert (await sweep(db_engine, intake_fake, retention_days=None))["departed"] == 0
    async with db_engine.connect() as conn:
        file_id = await conn.scalar(
            text("SELECT id FROM intake_files WHERE uploader_id = :u"), {"u": mentee}
        )
    await age(db_engine, str(file_id), hours=1)
    assert (await sweep(db_engine, intake_fake, retention_days=None))["departed"] == 1


async def test_a_deleted_uploaders_files_go_whatever_the_retention(
    files_client: httpx.AsyncClient, db_engine: AsyncEngine, intake_fake: FakeStorage
) -> None:
    """#280: an account deleted takes its files with it, used or not, even with
    retention unset. The answer row stays, as retention leaves it."""
    linked, mentor, headers = await a_linked_file(files_client, db_engine, "sweep-gone")
    unlinked = (await upload(files_client, headers)).json()["file_id"]
    _, other = await a_mentee(db_engine, "sweep-gone-live")
    kept = (await upload(files_client, other)).json()["file_id"]
    linked_row = await file_row(db_engine, linked) or {}
    keys = {
        "linked": linked_row["storage_key"],
        "unlinked": (await file_row(db_engine, unlinked) or {})["storage_key"],
        "kept": (await file_row(db_engine, kept) or {})["storage_key"],
    }
    await delete_account(db_engine, linked_row["uploader_id"])
    await age(db_engine, unlinked, hours=1)

    dry = await sweep(db_engine, intake_fake, retention_days=None, dry_run=True)
    assert dry["departed"] == 2
    assert keys["linked"] in intake_fake.objects

    counts = await sweep(db_engine, intake_fake, retention_days=None)

    assert counts["departed"] == 2
    assert keys["linked"] not in intake_fake.objects
    assert keys["unlinked"] not in intake_fake.objects
    row = await file_row(db_engine, linked)
    assert row is not None and row["deleted_at"] is not None and row["purged_at"] is not None
    assert await file_row(db_engine, unlinked) is None
    async with db_engine.connect() as conn:
        answers = (
            await conn.execute(
                text("SELECT count(*) FROM intake_answers WHERE file_storage_key = :k"),
                {"k": keys["linked"]},
            )
        ).scalar_one()
    assert answers == 1
    as_mentor = await files_client.get(
        f"/api/v1/intake-files/{linked}", headers=await signed_in(db_engine, mentor)
    )
    assert as_mentor.status_code == 404
    assert keys["kept"] in intake_fake.objects
    assert (await file_row(db_engine, kept) or {})["deleted_at"] is None
    assert (await sweep(db_engine, intake_fake, retention_days=None))["departed"] == 0


async def test_a_deleted_mentor_leaves_the_mentees_file_alone(
    files_client: httpx.AsyncClient, db_engine: AsyncEngine, intake_fake: FakeStorage
) -> None:
    """Only the uploader's account decides: the file is the mentee's."""
    linked, mentor, _ = await a_linked_file(files_client, db_engine, "sweep-mentor-gone")
    key_ = (await file_row(db_engine, linked) or {})["storage_key"]
    await delete_account(db_engine, mentor)

    counts = await sweep(db_engine, intake_fake, retention_days=None)

    assert counts["departed"] == 0
    assert key_ in intake_fake.objects
    assert (await file_row(db_engine, linked) or {})["deleted_at"] is None
