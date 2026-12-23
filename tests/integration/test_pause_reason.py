"""Why a mentor paused themselves, in their words (decision 390).

The pause takes an optional coded reason and an optional note. Both are the
current pause's state on the profile, beside `return_on`: changing the date may
change them, any listing clears them, admins and the mentor read them, and the
account purge clears the note while the reason stays.
"""

from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import admin_token, approved, status_event
from tests.integration.helpers.account_purge import FakeAdmin, FakeStorage, deleted, purge
from tests.integration.helpers.api_admin import make_user
from tests.integration.helpers.pause_return_date import a_mentor, local_today, pause_url, profile

from app.domain.enums import PauseReason
from app.domain.listing import PAUSE_NOTE_MAX_LENGTH
from conftest import bearer

pytestmark = [pytest.mark.db, pytest.mark.asyncio]


async def stored(engine: AsyncEngine, mentor: UUID) -> tuple[str, str | None, str | None]:
    """The profile's listing, reason and note."""
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT listing_status, pause_reason, pause_note FROM mentor_profiles "
                    "WHERE user_id = :m"
                ),
                {"m": mentor},
            )
        ).one()
        return (row[0], row[1], row[2])


async def admin_row(client: httpx.AsyncClient, token: str, mentor: UUID) -> dict[str, Any]:
    response = await client.get(
        "/api/v1/admin/mentors", params={"tab": "paused"}, headers=bearer(token)
    )
    assert response.status_code == 200, response.text
    return next(row for row in response.json()["data"] if row["user_id"] == str(mentor))


async def drawer(client: httpx.AsyncClient, token: str, mentor: UUID) -> dict[str, Any]:
    response = await client.get(f"/api/v1/admin/mentors/{mentor}", headers=bearer(token))
    assert response.status_code == 200, response.text
    return dict(response.json())


async def test_a_pause_keeps_its_reason_and_note_and_admins_read_them(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor, headers = await a_mentor(db_engine, "reason-given")

    response = await api_client.post(
        pause_url(mentor), json={"reason": "other", "note": "  Moving house  "}, headers=headers
    )

    assert response.status_code == 200, response.text
    assert await stored(db_engine, mentor) == ("unlisted", "other", "Moving house")
    token = await admin_token(db_engine)
    row = await admin_row(api_client, token, mentor)
    assert (row["paused_by"], row["paused_reason"]) == ("mentor", None)
    assert (row["mentor_pause_reason"], row["mentor_pause_note"]) == ("other", "Moving house")
    paused = (await drawer(api_client, token, mentor))["paused"]
    assert (paused["by"], paused["reason"]) == ("mentor", None)
    assert (paused["mentor_reason"], paused["mentor_note"]) == ("other", "Moving house")


@pytest.mark.parametrize(
    "reason", [member.value for member in PauseReason if member is not PauseReason.OTHER]
)
async def test_every_reason_but_other_may_be_given_without_a_note(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, reason: str
) -> None:
    mentor, headers = await a_mentor(db_engine, f"reason-{reason}")

    response = await api_client.post(pause_url(mentor), json={"reason": reason}, headers=headers)

    assert response.status_code == 200, response.text
    assert await stored(db_engine, mentor) == ("unlisted", reason, None)


async def test_the_mentor_reads_their_own_reason_while_paused_and_admins_the_return_date(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor, headers = await a_mentor(db_engine, "reads-own")
    back = local_today() + dt.timedelta(days=6)
    body = {"reason": "other", "note": "Exams", "return_on": str(back)}
    assert (await api_client.post(pause_url(mentor), json=body, headers=headers)).status_code == 200

    own = await profile(api_client, mentor, headers)
    assert (own["pause_reason"], own["pause_note"]) == ("other", "Exams")
    token = await admin_token(db_engine)
    assert (await admin_row(api_client, token, mentor))["return_on"] == str(back)
    assert (await drawer(api_client, token, mentor))["paused"]["return_on"] == str(back)
    # An admin reading the mentor's own profile does not get the mentor's words there.
    as_admin = await profile(api_client, mentor, bearer(token))
    assert (as_admin["pause_reason"], as_admin["pause_note"]) == (None, None)

    resume = pause_url(mentor).replace("/pause", "/resume")
    assert (await api_client.post(resume, headers=headers)).status_code == 200
    after = await profile(api_client, mentor, headers)
    assert (after["pause_reason"], after["pause_note"]) == (None, None)


async def test_an_undated_pause_shows_no_return_date_to_admins(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor, headers = await a_mentor(db_engine, "undated-admin")
    await api_client.post(pause_url(mentor), json={"reason": "taking_a_break"}, headers=headers)

    row = await admin_row(api_client, await admin_token(db_engine), mentor)

    assert (row["mentor_pause_reason"], row["return_on"]) == ("taking_a_break", None)


async def test_a_pause_without_a_reason_is_refused_and_nothing_pauses(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Required since the FE sends one on every pause (decision 390, enforced)."""
    mentor, headers = await a_mentor(db_engine, "no-reason")

    for body in (None, {}, {"return_on": str(local_today() + dt.timedelta(days=3))}):
        response = await api_client.post(pause_url(mentor), json=body, headers=headers)
        assert response.status_code == 422, (body, response.text)

    assert await stored(db_engine, mentor) == ("listed", None, None)


async def test_other_needs_a_note_and_any_other_reason_does_not(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor, headers = await a_mentor(db_engine, "other-note")

    for body in ({"reason": "other"}, {"reason": "other", "note": "   "}):
        response = await api_client.post(pause_url(mentor), json=body, headers=headers)
        assert response.status_code == 422, (body, response.text)
    assert await stored(db_engine, mentor) == ("listed", None, None)

    ok = await api_client.post(pause_url(mentor), json={"reason": "work_or_study"}, headers=headers)
    assert ok.status_code == 200, ok.text
    assert await stored(db_engine, mentor) == ("unlisted", "work_or_study", None)


@pytest.mark.parametrize(
    "body",
    [
        {"note": "No reason given with this"},
        {"reason": "bored"},
        {"reason": "other", "note": "x" * (PAUSE_NOTE_MAX_LENGTH + 1)},
    ],
    ids=["note-without-reason", "unknown-reason", "note-too-long"],
)
async def test_a_malformed_reason_is_refused_and_nothing_pauses(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, body: dict[str, str]
) -> None:
    mentor, headers = await a_mentor(db_engine, "bad-reason")

    response = await api_client.post(pause_url(mentor), json=body, headers=headers)

    assert response.status_code == 422, response.text
    assert await stored(db_engine, mentor) == ("listed", None, None)


async def test_the_longest_note_is_kept_whole(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor, headers = await a_mentor(db_engine, "long-note")
    note = "x" * PAUSE_NOTE_MAX_LENGTH

    response = await api_client.post(
        pause_url(mentor), json={"reason": "other", "note": note}, headers=headers
    )

    assert response.status_code == 200, response.text
    assert await stored(db_engine, mentor) == ("unlisted", "other", note)


async def test_changing_the_date_replaces_the_reason_and_note(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor, headers = await a_mentor(db_engine, "changes-reason")
    day = local_today()
    first = {"reason": "other", "note": "Exams", "return_on": str(day + dt.timedelta(days=5))}
    changed = {"reason": "travel_or_time_off", "return_on": str(day + dt.timedelta(days=9))}
    resent = {"reason": "travel_or_time_off", "return_on": str(day + dt.timedelta(days=12))}

    for body in (first, changed, resent):
        response = await api_client.post(pause_url(mentor), json=body, headers=headers)
        assert response.status_code == 200, response.text

    # The new reason replaced the old one and its note; one pause, one event.
    assert await stored(db_engine, mentor) == ("unlisted", "travel_or_time_off", None)
    async with db_engine.connect() as conn:
        events = await conn.scalar(
            text(
                "SELECT count(*) FROM mentor_status_events "
                "WHERE mentor_user_id = :m AND status_type = 'unlisted'"
            ),
            {"m": mentor},
        )
    assert events == 1


async def test_a_new_pause_starts_without_the_last_pauses_reason(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor, headers = await a_mentor(db_engine, "two-pauses")
    resume = pause_url(mentor).replace("/pause", "/resume")

    body = {"reason": "other", "note": "Busy"}
    await api_client.post(pause_url(mentor), json=body, headers=headers)
    assert (await api_client.post(resume, headers=headers)).status_code == 200
    # Resuming ends the pause, and its reason with it.
    assert await stored(db_engine, mentor) == ("listed", None, None)
    await api_client.post(pause_url(mentor), json={"reason": "too_few_requests"}, headers=headers)

    assert await stored(db_engine, mentor) == ("unlisted", "too_few_requests", None)
    row = await admin_row(api_client, await admin_token(db_engine), mentor)
    assert row["mentor_pause_reason"] == "too_few_requests"


async def test_an_admin_unlisting_shows_no_mentor_reason(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    admin = await make_user(db_engine, uuid4(), "holder@example.test", role="super_admin")
    held = await approved(db_engine, "admin-held-reason")
    await status_event(db_engine, held, "unlisted", by=admin, reason="Complaints")
    row = await admin_row(api_client, await admin_token(db_engine), held)

    assert (row["paused_by"], row["paused_reason"]) == ("admin", "Complaints")
    assert (row["mentor_pause_reason"], row["mentor_pause_note"]) == (None, None)


async def test_the_purge_clears_the_note_and_keeps_the_reason(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor, headers = await a_mentor(db_engine, "purged-reason")
    await api_client.post(
        pause_url(mentor), json={"reason": "other", "note": "Family matters"}, headers=headers
    )
    await deleted(db_engine, mentor, purge_in=-dt.timedelta(minutes=1))

    await purge(db_engine, FakeAdmin(), FakeStorage())

    assert (await stored(db_engine, mentor))[1:] == ("other", None)
