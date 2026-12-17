"""The admin Analytics Overview and Sessions tabs (PRD 31, decision 324).

One small platform, built by hand, whose every figure is worked out in the
comments: five requests (one moved, then held), decisions an hour apart,
a no-show with a reason, a review, a chat answered in three hours, and an
admin's session that no figure may count.
"""

from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import (
    admin_token,
    make_bookable_mentor,
    make_public_mentor,
    mark_open,
    status_event,
)

from app.core.config import Settings
from app.infra.storage.supabase import SupabaseStorage
from conftest import add_user, build_api_app, client_for

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

ROOT = "/api/v1/admin/analytics"
NOW = dt.datetime.now(dt.UTC)


def ago(days: float = 0, hours: float = 0) -> dt.datetime:
    return NOW - dt.timedelta(days=days, hours=hours)


async def person(conn: Any, *, admin: bool = False) -> UUID:
    user = await add_user(conn, f"{uuid4()}@example.test", primary_role="mentee", timezone="UTC")
    if admin:
        await conn.execute(
            text("INSERT INTO admin_users (user_id, admin_role) VALUES (:u, 'super_admin')"),
            {"u": user},
        )
    return user


async def session_row(
    conn: Any,
    mentor: UUID,
    mentee: UUID,
    *,
    status: str,
    created: dt.datetime,
    starts: dt.datetime,
    moved_from: UUID | None = None,
) -> UUID:
    return (
        await conn.execute(
            text(
                "INSERT INTO sessions (mentor_id, mentee_id, starts_at, duration_minutes, status, "
                "created_at, rescheduled_from_session_id) "
                "VALUES (:m, :e, :s, 30, :st, :c, :r) RETURNING id"
            ),
            {
                "m": mentor,
                "e": mentee,
                "s": starts,
                "st": status,
                "c": created,
                "r": moved_from,
            },
        )
    ).scalar_one()


async def decision(conn: Any, session: UUID, to: str, at: dt.datetime) -> None:
    await conn.execute(
        text(
            "INSERT INTO session_events (session_id, from_status, to_status, actor_type, "
            "created_at) VALUES (:s, 'pending_mentor_approval', :t, 'system', :at)"
        ),
        {"s": session, "t": to, "at": at},
    )


@pytest_asyncio.fixture
async def platform(db_engine: AsyncEngine) -> dict[str, UUID]:
    async with db_engine.begin() as conn:
        mentor, ada, bo, admin = (
            await person(conn),
            await person(conn),
            await person(conn),
            await person(conn, admin=True),
        )
        # R1: made 2 days ago, accepted 6 hours later, held yesterday.
        r1 = await session_row(conn, mentor, ada, status="completed", created=ago(2), starts=ago(1))
        await decision(conn, r1, "confirmed", ago(2) + dt.timedelta(hours=6))
        # R2: made 2 days ago, declined 2 hours later.
        r2 = await session_row(conn, mentor, bo, status="declined", created=ago(2), starts=ago(-3))
        await decision(conn, r2, "declined", ago(2) + dt.timedelta(hours=2))
        # R3: made 3 days ago, expired unanswered.
        r3 = await session_row(conn, mentor, bo, status="expired", created=ago(3), starts=ago(-4))
        await decision(conn, r3, "expired", ago(2, 12))
        # R4: made 3 days ago, moved, and the move was held 2 days ago.
        r4 = await session_row(
            conn, mentor, ada, status="withdrawn", created=ago(3), starts=ago(-5)
        )
        moved = await session_row(
            conn,
            mentor,
            ada,
            status="completed",
            created=ago(2, 20),
            starts=ago(2),
            moved_from=r4,
        )
        # The move went back for approval and was accepted: not a decision on
        # a new request, so the acceptance rate below is unchanged by it.
        await decision(conn, moved, "confirmed", ago(2, 19))
        # R5: made 4 days ago, confirmed at once, and Bo did not come.
        r5 = await session_row(conn, mentor, bo, status="no_show", created=ago(4), starts=ago(1, 3))
        await conn.execute(
            text(
                "INSERT INTO session_missed_reasons (session_id, user_id, reason) "
                "VALUES (:s, :u, 'forgot')"
            ),
            {"s": r5, "u": bo},
        )
        # R5 was confirmed at creation: its creation event is not a decision.
        await conn.execute(
            text(
                "INSERT INTO session_events (session_id, from_status, to_status, actor_type, "
                "created_at) VALUES (:s, NULL, 'confirmed', 'user', :at)"
            ),
            {"s": r5, "at": ago(4)},
        )
        # Left out: a session with an admin, made and held in the window, and
        # the reason somebody gave for missing it.
        with_admin = await session_row(
            conn, admin, ada, status="completed", created=ago(1), starts=ago(0, 5)
        )
        await conn.execute(
            text(
                "INSERT INTO session_missed_reasons (session_id, user_id, reason) "
                "VALUES (:s, :u, 'technical')"
            ),
            {"s": with_admin, "u": ada},
        )
        # One review of the mentor, an overall 4, written yesterday.
        await conn.execute(
            text(
                "INSERT INTO reviews (reviewed_by, reviewed_for, communication_rating, "
                "knowledge_rating, practicality_rating, support_rating, valuable_rating, "
                "overall_rating, nps_recommend_score, public_review, created_at) "
                "VALUES (:by, :for_, 3, 3, 3, 3, 3, 4, 9, 'Fine.', :at)"
            ),
            {"by": ada, "for_": mentor, "at": ago(1)},
        )
        # A chat Ada began 2 days ago, answered by the mentor 3 hours later.
        chat = (
            await conn.execute(
                text(
                    "INSERT INTO conversations (status, mentor_user_id, mentee_user_id) "
                    "VALUES ('accepted', :m, :e) RETURNING id"
                ),
                {"m": mentor, "e": ada},
            )
        ).scalar_one()
        for sender, at in ((ada, ago(2)), (mentor, ago(2) + dt.timedelta(hours=3))):
            await conn.execute(
                text(
                    "INSERT INTO messages (conversation_id, sender_id, message_type, body, "
                    "sent_at) VALUES (:c, :s, 'text', 'Hi', :at)"
                ),
                {"c": chat, "s": sender, "at": at},
            )
        # A chat Bo began yesterday and wrote in again: no reply from the mentor.
        quiet = (
            await conn.execute(
                text(
                    "INSERT INTO conversations (status, mentor_user_id, mentee_user_id) "
                    "VALUES ('accepted', :m, :e) RETURNING id"
                ),
                {"m": mentor, "e": bo},
            )
        ).scalar_one()
        for at in (ago(1), ago(1) + dt.timedelta(hours=1)):
            await conn.execute(
                text(
                    "INSERT INTO messages (conversation_id, sender_id, message_type, body, "
                    "sent_at) VALUES (:c, :s, 'text', 'Hi', :at)"
                ),
                {"c": quiet, "s": bo, "at": at},
            )
        # A migrated mentee created today: not a sign-up.
        await add_user(
            conn,
            f"{uuid4()}@example.test",
            primary_role="mentee",
            timezone="UTC",
            legacy_bubble_id=f"legacy-{uuid4()}",
        )
    return {"mentor": mentor, "ada": ada, "bo": bo}


async def read(
    engine: AsyncEngine, storage: SupabaseStorage | None, tab: str, **query: str
) -> dict[str, Any]:
    app = build_api_app(engine, storage, Settings(_env_file=None, admin_analytics_enabled=True))
    token = await admin_token(engine)
    async with client_for(app) as client:
        answer: httpx.Response = await client.get(
            f"{ROOT}/{tab}", params=query, headers={"Authorization": f"Bearer {token}"}
        )
    assert answer.status_code == 200, answer.text
    assert answer.headers["Cache-Control"] == "private, no-store"
    return answer.json()


@pytest.mark.usefixtures("platform")
async def test_sessions_tab_counts_requests_decisions_and_outcomes(
    db_engine: AsyncEngine, api_storage: SupabaseStorage | None
) -> None:
    body = await read(db_engine, api_storage, "sessions", window="7d")
    kpis = body["kpis"]
    # Five requests: the move and the admin's session are not requests.
    assert kpis["requests"] == {"value": 5, "previous": 0}
    # Accepted 1 of 3 decided (accepted, declined, expired).
    assert kpis["acceptance_rate"]["value"] == 33.3
    # Replies took 6 and 2 hours.
    assert kpis["median_reply_hours"]["value"] == 4.0
    # Held: R1 and the move; no-show: R5.
    assert kpis["show_up_rate"]["value"] == 66.7
    # Ada held two, and nobody else held any.
    assert kpis["repeat_booking_rate"]["value"] == 100.0
    assert kpis["average_rating"] == {"value": 4.0, "previous": None}
    assert kpis["review_rate"]["value"] == 50.0
    assert kpis["reports"]["value"] == 0
    # R4 became completed through its move.
    assert body["outcomes"] == {
        "requests": 5,
        "completed": 2,
        "cancelled": 0,
        "expired": 1,
        "no_show": 1,
        "declined": 1,
    }
    assert body["top_no_show_reason"] == {"reason": "forgot", "share": 100.0}
    guard = body["guardrails"]
    assert guard["no_show_rate"]["value"] == 33.3
    assert guard["request_expiry_rate"]["value"] == 33.3
    assert guard["credit_expiry_rate"] == {"value": None, "previous": None}


@pytest.mark.usefixtures("platform")
async def test_compare_false_nulls_every_previous(
    db_engine: AsyncEngine, api_storage: SupabaseStorage | None
) -> None:
    body = await read(db_engine, api_storage, "sessions", window="7d", compare="false")
    assert all(metric["previous"] is None for metric in body["kpis"].values())
    overview = await read(db_engine, api_storage, "overview", window="7d", compare="false")
    assert overview["north_star"]["completed"]["previous"] is None
    assert all(point["previous"] is None for point in overview["north_star"]["series"])


@pytest.mark.usefixtures("platform")
async def test_overview_north_star_sub_tracks_and_features(
    db_engine: AsyncEngine, api_storage: SupabaseStorage | None
) -> None:
    body = await read(db_engine, api_storage, "overview", window="7d")
    star = body["north_star"]
    assert star["completed"] == {"value": 2, "previous": 0}
    assert star["unit"] == "day"
    assert len(star["series"]) == 7
    assert sum(point["value"] for point in star["series"]) == 2
    assert all(point["previous"] == 0 for point in star["series"])
    subs = body["sub_tracks"]
    assert subs["unique_mentees"]["value"] == 1
    assert subs["mentors_delivered"]["value"] == 1
    assert subs["sessions_per_mentee"]["value"] == 2.0

    features = {f["key"]: f for f in body["features"]}
    assert [f["key"] for f in body["features"]] == [
        "booking",
        "explore",
        "messaging",
        "mentor_supply",
        "invites",
        "mentee_activation",
        "mentee_first_booking",
        "mentor_activation",
    ]
    # Two of five requests became completed sessions.
    assert features["booking"]["value"] == {"value": 40.0, "previous": None}
    assert len(features["booking"]["spark"]) == 8
    assert features["explore"] == {
        "key": "explore",
        "value": None,
        "spark": None,
        "contribution": None,
    }
    # Two chats begun; only Ada's was answered by the other person.
    assert features["messaging"]["value"]["value"] == 50.0
    # Confirmed in the window: R1 (a message 6 hours before) and R5 (none).
    assert features["messaging"]["contribution"] == 50.0
    assert features["mentor_supply"]["spark"] is None
    # Signed up in the window: the mentor, Ada and Bo (the admin and the
    # migrated mentee are not sign-ups); Ada had a completed session.
    assert features["mentee_activation"]["value"]["value"] == 33.3
    # Of the same three, Ada and Bo asked for a session within 7 days (Bo's
    # were declined and expired: a request counts, whatever it became).
    assert features["mentee_first_booking"]["value"]["value"] == 66.7
    assert len(features["mentee_first_booking"]["spark"]) == 8
    assert features["mentee_first_booking"]["contribution"] is None
    assert features["invites"]["value"] == {"value": None, "previous": None}
    assert features["mentor_activation"]["value"] == {"value": None, "previous": None}
    assert features["mentor_supply"]["value"]["previous"] is None


@pytest.mark.usefixtures("platform")
async def test_a_message_after_confirmation_is_not_a_message_first(
    db_engine: AsyncEngine, api_storage: SupabaseStorage | None
) -> None:
    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE messages SET sent_at = now()"))
    body = await read(db_engine, api_storage, "overview", window="7d")
    features = {f["key"]: f for f in body["features"]}
    assert features["messaging"]["contribution"] == 0.0


async def test_fifteen_days_draw_by_seven_day_buckets(
    db_engine: AsyncEngine, api_storage: SupabaseStorage | None
) -> None:
    today = NOW.date()
    first = (today - dt.timedelta(days=14)).isoformat()
    body = await read(
        db_engine, api_storage, "overview", **{"from": first, "to": today.isoformat()}
    )
    star = body["north_star"]
    assert star["unit"] == "week"
    assert [point["start"] for point in star["series"]] == [
        first,
        (today - dt.timedelta(days=7)).isoformat(),
        today.isoformat(),
    ]


@pytest.mark.usefixtures("platform")
async def test_a_tab_is_served_from_cache_but_alerts_are_not(
    db_engine: AsyncEngine, api_storage: SupabaseStorage | None
) -> None:
    app = build_api_app(
        db_engine, api_storage, Settings(_env_file=None, admin_analytics_enabled=True)
    )
    headers = {"Authorization": f"Bearer {await admin_token(db_engine)}"}
    async with client_for(app) as client:
        first = (
            await client.get(f"{ROOT}/sessions", params={"window": "7d"}, headers=headers)
        ).json()
        # The platform goes quiet: no request or sign-up in the last 7 days.
        async with db_engine.begin() as conn:
            await conn.execute(
                text("UPDATE sessions SET created_at = created_at - interval '30 days'")
            )
            await conn.execute(
                text("UPDATE users SET created_at = created_at - interval '30 days'")
            )
        again = (
            await client.get(f"{ROOT}/sessions", params={"window": "7d"}, headers=headers)
        ).json()
        other = (
            await client.get(f"{ROOT}/sessions", params={"window": "30d"}, headers=headers)
        ).json()
    assert again["kpis"] == first["kpis"]
    # Sign-ups were made today; after they move back, the sign-up alert fires.
    assert "no_signups" not in [x["key"] for x in first["alerts"]]
    assert "no_signups" in [x["key"] for x in again["alerts"]]
    # Another window is another key, read fresh: the requests now sit 30+ days back.
    assert other["kpis"]["requests"]["value"] == 0


async def test_supply_invites_and_mentor_activation_read_real_values(
    db_engine: AsyncEngine, api_storage: SupabaseStorage | None
) -> None:
    # Two listed mentors approved 5 days ago; only Ada can be booked and shows
    # a free time within 14 days. Bo is listed but has no offering or hours.
    ada = await make_bookable_mentor(db_engine, "ada")
    bo = await make_public_mentor(db_engine, "bo")
    await mark_open(db_engine, ada)
    for mentor in (ada, bo):
        await status_event(db_engine, mentor, "approved", by=None, days_ago=5)
    async with db_engine.begin() as conn:
        mentee = await person(conn)
        # Ada held a session 2 days after approval: she counts toward sessions.
        await session_row(conn, ada, mentee, status="completed", created=ago(4), starts=ago(3))
        # Two invites made yesterday; one invitee qualified and held a session.
        invitee = await person(conn)
        for code, who, qualified in (("c-1", invitee, True), ("c-2", None, False)):
            await conn.execute(
                text(
                    "INSERT INTO referrals (referrer_id, code, invitee_user_id, created_at, "
                    "signed_up_at, qualified_at) VALUES (:r, :c, :i, :at, :q, :q)"
                ),
                {
                    "r": mentee,
                    "c": code,
                    "i": who,
                    "at": ago(1),
                    "q": ago(1) if qualified else None,
                },
            )
        await session_row(conn, ada, invitee, status="completed", created=ago(1), starts=ago(0, 5))
        # Sessions with an admin count nowhere: not for Bo's activation, not
        # for the second invitee, not for a new mentee's activation.
        admin = await person(conn, admin=True)
        await session_row(conn, bo, admin, status="completed", created=ago(3), starts=ago(2))
        await conn.execute(
            text("UPDATE referrals SET invitee_user_id = :i WHERE code = 'c-2'"),
            {"i": (late := await person(conn))},
        )
        await session_row(conn, admin, late, status="completed", created=ago(1), starts=ago(0, 3))
        # Mentees who signed up in the window: the mentee, the invitee and the
        # late invitee (mentors and the admin are not mentees); the mentee and
        # the invitee held a session with Ada, the late one only with an admin.
        await conn.execute(
            text("UPDATE users SET primary_role = 'mentor' WHERE id IN (:a, :b)"),
            {"a": ada, "b": bo},
        )
    body = await read(db_engine, api_storage, "overview", window="7d")
    features = {f["key"]: f for f in body["features"]}
    # Listed: Ada and Bo; a free time within 14 days: Ada.
    assert features["mentor_supply"]["value"] == {"value": 50.0, "previous": None}
    # Approved in the window: Ada and Bo; taking bookings now: Ada.
    assert features["mentor_activation"]["value"]["value"] == 50.0
    assert features["mentor_activation"]["contribution"] == 1
    # Two invites made, one qualified; its invitee held a session.
    assert features["invites"]["value"]["value"] == 50.0
    assert features["invites"]["contribution"] == 1
    assert features["mentee_activation"]["value"]["value"] == 66.7
    # The late invitee's only request was with an admin: not a first booking.
    assert features["mentee_first_booking"]["value"]["value"] == 66.7


async def test_a_first_booking_counts_only_within_seven_days_of_sign_up(
    db_engine: AsyncEngine, api_storage: SupabaseStorage | None
) -> None:
    async with db_engine.begin() as conn:
        mentor, quick, slow, none = [await person(conn) for _ in range(4)]
        await conn.execute(
            text("UPDATE users SET primary_role = 'mentor' WHERE id = :m"), {"m": mentor}
        )
        await conn.execute(
            text("UPDATE users SET created_at = :at WHERE id IN (:q, :s, :n)"),
            {"at": ago(20), "q": quick, "s": slow, "n": none},
        )
        # Six days and 23 hours after signing up: inside the 7 days.
        await session_row(
            conn,
            mentor,
            quick,
            status="pending_mentor_approval",
            created=ago(13, 1),
            starts=ago(-1),
        )
        # Eight days after: too late to count.
        await session_row(
            conn, mentor, slow, status="pending_mentor_approval", created=ago(12), starts=ago(-2)
        )
    body = await read(db_engine, api_storage, "overview", window="30d")
    features = {f["key"]: f for f in body["features"]}
    # Three mentees signed up in the window; only Quick booked in the first week.
    assert features["mentee_first_booking"]["value"]["value"] == 33.3


async def test_tz_reads_the_days_in_that_zone_and_keys_the_cache(
    db_engine: AsyncEngine, api_storage: SupabaseStorage | None
) -> None:
    # Completed at 23:30 UTC on 15 March: already 16 March in Lagos (UTC+1).
    async with db_engine.begin() as conn:
        mentor, mentee = await person(conn), await person(conn)
        late = dt.datetime(2025, 3, 15, 23, 30, tzinfo=dt.UTC)
        await session_row(conn, mentor, mentee, status="completed", created=late, starts=late)
    app = build_api_app(
        db_engine, api_storage, Settings(_env_file=None, admin_analytics_enabled=True)
    )
    headers = {"Authorization": f"Bearer {await admin_token(db_engine)}"}
    day = {"from": "2025-03-16", "to": "2025-03-16"}
    async with client_for(app) as client:
        # Same app, same dates: a zone is its own cache entry.
        utc = (await client.get(f"{ROOT}/overview", params=day, headers=headers)).json()
        lagos = (
            await client.get(
                f"{ROOT}/overview", params={**day, "tz": "Africa/Lagos"}, headers=headers
            )
        ).json()
        bad = await client.get(f"{ROOT}/overview", params={**day, "tz": "Lagos"}, headers=headers)
    assert utc["window"]["tz"] == "UTC"
    assert utc["north_star"]["completed"] == {"value": 0, "previous": 1}
    assert lagos["window"] == {
        "from": "2025-03-16",
        "to": "2025-03-16",
        "previous_from": "2025-03-15",
        "previous_to": "2025-03-15",
        "tz": "Africa/Lagos",
    }
    assert lagos["north_star"]["completed"] == {"value": 1, "previous": 0}
    assert lagos["north_star"]["series"] == [{"start": "2025-03-16", "value": 1, "previous": 0}]
    assert bad.status_code == 422
    assert bad.json()["type"] == "/problems/analytics-window"
    assert bad.json()["errors"][0]["pointer"] == "/query/tz"


@pytest.mark.usefixtures("platform")
async def test_overview_minutes_are_the_completed_sessions_counted_minutes(
    db_engine: AsyncEngine, api_storage: SupabaseStorage | None
) -> None:
    """Decision 383: the minutes of the sessions `north_star.completed` counts,
    each the longer of booked and measured (decision 281). The no-show and the
    admin's session add nothing."""
    async with db_engine.begin() as conn:
        # R1 was measured at 45 of its 30 booked; the move ran short, 20 of 30.
        await conn.execute(
            text(
                "UPDATE sessions SET measured_minutes = CASE WHEN starts_at < :cut "
                "THEN 20 ELSE 45 END WHERE status = 'completed' "
                "AND mentor_id = (SELECT mentor_id FROM sessions WHERE status = 'no_show')"
            ),
            {"cut": ago(1, 12)},
        )
    body = await read(db_engine, api_storage, "overview", window="7d")
    minutes = body["minutes"]
    assert minutes["delivered"] == {"value": 75, "previous": 0}
    star = body["north_star"]["series"]
    assert [p["start"] for p in minutes["series"]] == [p["start"] for p in star]
    assert sum(p["value"] for p in minutes["series"]) == 75
    assert all(p["previous"] == 0 for p in minutes["series"])

    plain = await read(db_engine, api_storage, "overview", window="7d", compare="false")
    assert plain["minutes"]["delivered"]["previous"] is None
    assert all(p["previous"] is None for p in plain["minutes"]["series"])


async def test_minutes_to_date_run_from_the_quarter_and_the_year_to_the_last_day(
    db_engine: AsyncEngine, api_storage: SupabaseStorage | None
) -> None:
    """Quarter and year to date end with the range's last day, not today: a
    session after it counts in neither. 2026 has no target, so no pace."""
    async with db_engine.begin() as conn:
        mentor, mentee = await person(conn), await person(conn)
        for day, minutes in (
            (dt.date(2026, 9, 30), 45),  # Q3: the year only
            (dt.date(2026, 10, 5), 60),  # Q4, before the range
            (dt.date(2026, 11, 3), 30),  # in the range
            (dt.date(2026, 11, 20), 90),  # after the range's last day
        ):
            at = dt.datetime.combine(day, dt.time(9), tzinfo=dt.UTC)
            held = await session_row(
                conn, mentor, mentee, status="completed", created=at, starts=at
            )
            await conn.execute(
                text("UPDATE sessions SET duration_minutes = :d WHERE id = :s"),
                {"d": minutes, "s": held},
            )
    body = await read(
        db_engine, api_storage, "overview", **{"from": "2026-11-01", "to": "2026-11-07"}
    )
    minutes = body["minutes"]
    assert minutes["delivered"] == {"value": 30, "previous": 0}
    assert minutes["quarter"] == {
        "label": "2026-Q4",
        "first": "2026-10-01",
        "last": "2026-12-31",
        "target": None,
        "delivered": 90,
        "expected_by_now": None,
        "on_pace": None,
    }
    assert minutes["year"] == {
        "year": 2026,
        "target": None,
        "delivered": 135,
        "expected_by_now": None,
        "on_pace": None,
    }
