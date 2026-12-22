"""Delivery rate and who missed on the Sessions tab (decision 384).

One mentor's week, 1-7 November 2026, every session worked out by hand.
"""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from tests.integration.factories import admin_token
from tests.integration.helpers.api_admin_analytics_delivery import ROOT, at, booked, person

from app.core.config import Settings
from app.infra.db.analytics_alerts import active_alerts
from app.infra.storage.supabase import SupabaseStorage
from conftest import build_api_app, client_for

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

#: The default `MENTEE_CANCEL_REFUND_HOURS`.
NOTICE = dt.timedelta(hours=12)


async def test_delivery_counts_each_due_session_under_one_reason(
    db_engine: AsyncEngine, api_storage: SupabaseStorage | None
) -> None:
    async with db_engine.begin() as conn:
        mentor, mentee = await person(conn), await person(conn)
        await booked(conn, mentor, mentee, "completed", at(2), mentor_row="attended")
        await booked(
            conn, mentor, mentee, "no_show", at(2, 12), mentor_row="no_show", mentee_row="attended"
        )
        await booked(
            conn, mentor, mentee, "no_show", at(3), mentor_row="attended", mentee_row="no_show"
        )
        await booked(
            conn, mentor, mentee, "no_show", at(3, 12), mentor_row="no_show", mentee_row="no_show"
        )
        await booked(conn, mentor, mentee, "no_show", at(4))
        # Late: 2 hours and 1 hour before the start, inside the 12-hour window.
        start = at(5)
        await booked(
            conn,
            mentor,
            mentee,
            "cancelled",
            start,
            cancelled=("user", mentor, start - dt.timedelta(hours=2)),
        )
        start = at(5, 12)
        await booked(
            conn,
            mentor,
            mentee,
            "cancelled",
            start,
            cancelled=("user", mentee, start - dt.timedelta(hours=1)),
        )
        # Exactly 12 hours' notice is in time, as the refund rule has it.
        start = at(6)
        await booked(
            conn,
            mentor,
            mentee,
            "cancelled",
            start,
            cancelled=("user", mentee, start - dt.timedelta(hours=12)),
        )
        # An admin's late cancel is nobody's miss.
        start = at(6, 12)
        await booked(
            conn,
            mentor,
            mentee,
            "cancelled",
            start,
            cancelled=("admin", mentor, start - dt.timedelta(hours=1)),
        )
        await booked(conn, mentor, mentee, "expired", at(7))
        # The newest cancel decides: the mentee's late cancel was overtaken by
        # an admin's, so nobody missed it.
        start = at(4, 18)
        twice = await booked(
            conn,
            mentor,
            mentee,
            "cancelled",
            start,
            cancelled=("user", mentee, start - dt.timedelta(hours=2)),
        )
        await conn.execute(
            text(
                "INSERT INTO session_events (session_id, from_status, to_status, actor_type, "
                "actor_id, created_at) VALUES (:s, 'cancelled', 'cancelled', 'admin', :a, :at)"
            ),
            {"s": twice, "a": mentor, "at": start - dt.timedelta(hours=1)},
        )
        # Cancelled after it began: late, as the refund rule has it.
        start = at(7, 6)
        await booked(
            conn,
            mentor,
            mentee,
            "cancelled",
            start,
            cancelled=("user", mentee, start + dt.timedelta(minutes=20)),
        )
        # The previous week: one held, so the comparison lines up.
        await booked(conn, mentor, mentee, "completed", at(28, month=10))
        # Outside the week: not due.
        await booked(conn, mentor, mentee, "completed", at(10))
        await booked(conn, mentor, mentee, "confirmed", at(7, 20))

    app = build_api_app(
        db_engine, api_storage, Settings(_env_file=None, admin_analytics_enabled=True)
    )
    token = await admin_token(db_engine)
    async with client_for(app) as client:
        answer = await client.get(
            f"{ROOT}/sessions",
            params={"from": "2026-11-01", "to": "2026-11-07"},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert answer.status_code == 200, answer.text
    delivery = answer.json()["delivery"]
    assert delivery["due"] == {"value": 9, "previous": 1}
    assert delivery["delivered"] == {"value": 1, "previous": 1}
    assert delivery["rate"] == {"value": 11.1, "previous": 100.0}
    assert delivery["missed"] == {
        "mentor_absent": {"value": 1, "previous": 0},
        "mentee_absent": {"value": 1, "previous": 0},
        "both_absent": {"value": 1, "previous": 0},
        "unrecorded": {"value": 1, "previous": 0},
        "late_cancel_mentor": {"value": 1, "previous": 0},
        "late_cancel_mentee": {"value": 2, "previous": 0},
        "expired": {"value": 1, "previous": 0},
    }
    # 2026 has no target.
    assert delivery["missed_target"] is None
    assert delivery["off_target"] is None


async def test_the_alert_fires_on_a_week_missed_above_the_quarters_target(
    db_engine: AsyncEngine,
) -> None:
    """3-9 March 2027, Q1's 35%: 6 of 10 missed fires, 3 of 10 does not."""
    async with db_engine.begin() as conn:
        mentor, mentee = await person(conn), await person(conn)
        for day in range(3, 10):
            await booked(conn, mentor, mentee, "completed", at(day, month=3, year=2027))
        for day in (3, 4, 5):
            await booked(conn, mentor, mentee, "no_show", at(day, 14, month=3, year=2027))
    now = at(10, 6, month=3, year=2027)
    async with AsyncSession(db_engine) as session:
        keys = [a.key for a in await active_alerts(session, now, NOTICE)]
    assert "delivery_off_target" not in keys

    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE sessions SET status = 'no_show' WHERE starts_at IN (:a, :b, :c)"),
            {
                "a": at(6, month=3, year=2027),
                "b": at(7, month=3, year=2027),
                "c": at(8, month=3, year=2027),
            },
        )
    async with AsyncSession(db_engine) as session:
        alerts = {a.key: a for a in await active_alerts(session, now, NOTICE)}
    assert alerts["delivery_off_target"].body.startswith("Only 4 of 10 sessions")
