"""Mentor reliability (decision 385): the drawer's score and the Sessions
tab's least reliable, through the API."""

from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import admin_token, make_public_mentor
from tests.integration.helpers.api_admin_analytics import a_user, app_for
from tests.integration.helpers.api_admin_analytics_delivery import ROOT, at, booked, person

from app.infra.storage.supabase import SupabaseStorage
from conftest import client_for

pytestmark = [pytest.mark.db, pytest.mark.asyncio]


async def observed(conn: Any, session: UUID, evidence: str) -> None:
    """The settlement's event for a no-show, with how it was decided."""
    await conn.execute(
        text(
            "INSERT INTO session_events (session_id, from_status, to_status, actor_type, "
            "metadata) VALUES (:s, 'confirmed', 'no_show', 'system', "
            "jsonb_build_object('evidence', CAST(:e AS text)))"
        ),
        {"s": session, "e": evidence},
    )


async def week_of(conn: Any, mentor: UUID, mentee: UUID) -> None:
    """Kept 4, missed 6, and four sessions that count for neither."""
    for day in (2, 3, 4):
        await booked(conn, mentor, mentee, "completed", at(day))
    # Only the mentee missed: the mentor kept it.
    await booked(
        conn, mentor, mentee, "no_show", at(5), mentor_row="attended", mentee_row="no_show"
    )
    # The mentor missed, and Daily saw it.
    seen = await booked(
        conn, mentor, mentee, "no_show", at(5, 12), mentor_row="no_show", mentee_row="attended"
    )
    await observed(conn, seen, "observed")
    # Both missed, and Daily saw it: the mentor's miss too.
    both = await booked(
        conn, mentor, mentee, "no_show", at(3, 12), mentor_row="no_show", mentee_row="no_show"
    )
    await observed(conn, both, "observed")
    # Daily's records could not be read: not counted.
    unread = await booked(
        conn, mentor, mentee, "no_show", at(2, 12), mentor_row="no_show", mentee_row="attended"
    )
    await observed(conn, unread, "unverified")
    # The mentor "missed" on Join presses alone: not counted.
    pressed = await booked(
        conn, mentor, mentee, "no_show", at(6), mentor_row="no_show", mentee_row="attended"
    )
    await observed(conn, pressed, "reported")
    start = at(6, 12)
    await booked(
        conn,
        mentor,
        mentee,
        "cancelled",
        start,
        cancelled=("user", mentor, start - dt.timedelta(hours=1)),
    )
    # The mentee's late cancel is not the mentor's.
    start = at(7)
    await booked(
        conn,
        mentor,
        mentee,
        "cancelled",
        start,
        cancelled=("user", mentee, start - dt.timedelta(hours=1)),
    )
    # Three never answered, so each kind of miss has its own count.
    for hour in (12, 16, 18):
        await booked(conn, mentor, mentee, "expired", at(7, hour))
    # Migrated from the legacy app: not counted, even completed.
    legacy = await booked(conn, mentor, mentee, "completed", at(4, 12))
    await conn.execute(
        text("UPDATE sessions SET legacy_bubble_id = :b WHERE id = :s"),
        {"b": f"legacy-{uuid4()}", "s": legacy},
    )


async def test_the_drawer_scores_what_the_mentor_kept_and_missed(
    db_engine: AsyncEngine, api_storage: SupabaseStorage | None
) -> None:
    mentor = await make_public_mentor(db_engine, "scored")
    few = await make_public_mentor(db_engine, "few")
    admin = await a_user(db_engine, admin=True)
    async with db_engine.begin() as conn:
        mentee = await person(conn)
        await week_of(conn, mentor, mentee)
        # An admin mentee's sessions are not counted.
        for day in (2, 3, 4):
            await booked(conn, few, admin, "completed", at(day))
        for day in (5, 6, 7, 1):
            await booked(conn, few, mentee, "completed", at(day))
    token = await admin_token(db_engine)
    async with client_for(app_for(db_engine, api_storage)) as client:
        scored = await client.get(
            f"/api/v1/admin/mentors/{mentor}", headers={"Authorization": f"Bearer {token}"}
        )
        short = await client.get(
            f"/api/v1/admin/mentors/{few}", headers={"Authorization": f"Bearer {token}"}
        )
    assert scored.status_code == 200, scored.text
    assert scored.json()["stats"]["reliability"] == {
        "score": 40.0,
        "kept": 4,
        "missed": 6,
        # The split sums to `missed`: two absences Daily saw, one late cancel,
        # three requests never answered.
        "mentor_absent": 2,
        "late_cancel": 1,
        "expired": 3,
    }
    assert short.json()["stats"]["reliability"] == {
        "score": None,
        "kept": 4,
        "missed": 0,
        "mentor_absent": 0,
        "late_cancel": 0,
        "expired": 0,
    }


async def test_sessions_lists_the_least_reliable_in_the_window(
    db_engine: AsyncEngine, api_storage: SupabaseStorage | None
) -> None:
    shaky = await make_public_mentor(db_engine, "shaky")
    steady = await make_public_mentor(db_engine, "steady")
    few = await make_public_mentor(db_engine, "few")
    async with db_engine.begin() as conn:
        mentee = await person(conn)
        await week_of(conn, shaky, mentee)
        for day in (2, 3, 4, 5, 6):
            await booked(conn, steady, mentee, "completed", at(day))
        for day in (2, 3, 4, 5):
            await booked(conn, few, mentee, "completed", at(day))
        # Outside the window: not counted.
        await booked(conn, few, mentee, "completed", at(20))
    token = await admin_token(db_engine)
    async with client_for(app_for(db_engine, api_storage)) as client:
        answer = await client.get(
            f"{ROOT}/sessions",
            params={"from": "2026-11-01", "to": "2026-11-07"},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert answer.status_code == 200, answer.text
    listed = answer.json()["least_reliable"]
    assert [(m["mentor_id"], m["score"], m["kept"], m["missed"]) for m in listed] == [
        (str(shaky), 40.0, 4, 6),
        (str(steady), 100.0, 5, 0),
    ]
    assert set(listed[0]) == {"mentor_id", "first_name", "last_name", "score", "kept", "missed"}
