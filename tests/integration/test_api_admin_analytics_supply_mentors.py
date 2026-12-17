"""Supply's delivering mentors and help areas (decision 386), through the API."""

from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import (
    admin_token,
    make_bookable_mentor,
    make_public_mentor,
)
from tests.integration.test_api_admin_analytics import app_for
from tests.integration.test_api_admin_analytics_delivery import ROOT, at, booked, person
from tests.integration.test_api_admin_analytics_supply import mentee, profile_deleted

from app.infra.storage.supabase import SupabaseStorage
from conftest import client_for

pytestmark = [pytest.mark.db, pytest.mark.asyncio]


async def completed(
    conn: Any, mentor: UUID, mentee: UUID, starts: dt.datetime, minutes: int
) -> None:
    session = await booked(conn, mentor, mentee, "completed", starts)
    await conn.execute(
        text("UPDATE sessions SET duration_minutes = :d WHERE id = :s"),
        {"d": minutes, "s": session},
    )


async def offers(engine: AsyncEngine, mentor: UUID, *slugs: str) -> None:
    async with engine.begin() as conn:
        for slug in slugs:
            await conn.execute(
                text(
                    "INSERT INTO mentor_service_offerings (mentor_user_id, service_offering_id) "
                    "SELECT :m, id FROM service_offerings WHERE slug = :s"
                ),
                {"m": mentor, "s": slug},
            )


async def needs(engine: AsyncEngine, user: UUID, *slugs: str) -> None:
    async with engine.begin() as conn:
        for slug in slugs:
            await conn.execute(
                text(
                    "INSERT INTO mentee_goal_needs (user_id, service_offering_id) "
                    "SELECT :u, id FROM service_offerings WHERE slug = :s"
                ),
                {"u": user, "s": slug},
            )


async def test_supply_counts_delivering_mentors_and_help_areas(
    db_engine: AsyncEngine, api_storage: SupabaseStorage | None
) -> None:
    bookable = await make_bookable_mentor(db_engine, "bookable")
    listed = await make_public_mentor(db_engine, "listed")
    gone = await make_public_mentor(db_engine, "gone")
    await profile_deleted(db_engine, gone)
    await offers(db_engine, bookable, "school-selection")
    await offers(db_engine, listed, "test-preparation")

    async with db_engine.begin() as conn:
        other, quiet, early, learner = [await person(conn) for _ in range(4)]
        # 1-7 Nov: three mentors complete four sessions; one only had a no-show.
        await completed(conn, bookable, learner, at(2), 30)
        await completed(conn, bookable, learner, at(3), 30)
        await completed(conn, listed, learner, at(4), 90)
        await completed(conn, other, learner, at(5), 30)
        await booked(conn, quiet, learner, "no_show", at(6))
        # October: in the quarter, not the week.
        await completed(conn, early, learner, at(20, month=10), 30)

    # Two mentees need school selection, one of them test preparation too;
    # nobody bookable offers test preparation, so it is the neediest.
    first = await mentee(db_engine)
    second = await mentee(db_engine)
    await needs(db_engine, first, "school-selection", "test-preparation")
    await needs(db_engine, second, "school-selection")
    # An offering switched off is not a help area.
    await needs(db_engine, second, "interview-preparation")
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE service_offerings SET is_active = false "
                "WHERE slug = 'interview-preparation'"
            )
        )

    app = app_for(db_engine, api_storage)
    token = await admin_token(db_engine)
    async with client_for(app) as client:
        answer = await client.get(
            f"{ROOT}/supply",
            params={"from": "2026-11-01", "to": "2026-11-07"},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["mentors"] == {
        "active": 3,
        "approved": 2,
        "bookable": 1,
        "sessions_per_mentor": 1.3,
        "top_share": 100.0,
        "quarter": {
            "label": "2026-Q4",
            "first": "2026-10-01",
            "last": "2026-12-31",
            "active": 4,
            "target": None,
            "reached": None,
        },
    }
    assert body["by_help_area"] == [
        {
            "key": "test-preparation",
            "name": "Test preparation",
            "mentees": 1,
            "bookable_mentors": 0,
        },
        {
            "key": "school-selection",
            "name": "School selection",
            "mentees": 2,
            "bookable_mentors": 1,
        },
    ]
