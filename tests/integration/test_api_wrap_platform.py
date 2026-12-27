"""The Platform wrap: `/api/v1/wraps/{key}/platform` and `/public/{year}`
(decision 379, PRD 32).

Each test builds one small platform on a day of its own (`Day`): an edition
pair over that day, two mentors, sessions requested and held on it, and a
mentee named something no response may carry. Every figure but the all-time
ones counts that day alone, so it is exact whatever else the database holds.
"""

from __future__ import annotations

import datetime as dt
import json
import random
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import add_session, make_public_mentor, token_for
from tests.integration.helpers.api_preview_sessions import an_admin, start
from tests.integration.helpers.api_preview_swap import previewing
from tests.integration.helpers.api_wraps import move, switch
from tests.integration.helpers.wrap_edition_script import APP, call

from app.api.deps import wraps as wraps_deps
from app.api.deps.public_pages import KeptPages
from app.core.config import Settings
from app.domain.rate_limits import SlidingWindow
from app.infra.etl.cli import EXIT_OK
from conftest import PROBLEM_JSON, add_user, bearer, build_api_app, client_for

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

BASE = "/api/v1/wraps"
QUOTE = "EduFurther found me the mentor who got my application over the line."


def app_client(engine: AsyncEngine, **settings: Any) -> httpx.AsyncClient:
    values = {
        "mentor_wrap_enabled": True,
        "platform_wrap_enabled": True,
        "app_base_url": APP,
        "preview_as_user_enabled": True,
    } | settings
    return client_for(build_api_app(engine, None, Settings(_env_file=None, **values)))


@dataclass
class Day:
    """A platform edition and a letter edition of one year, both over ``day``."""

    key: str
    letter: str
    year: int
    day: dt.datetime
    listed: uuid.UUID | None = None
    paused: uuid.UUID | None = None
    pending: uuid.UUID | None = None
    blank: uuid.UUID | None = None
    mentee_name: str = ""
    review: str = ""


@pytest_asyncio.fixture
async def day(db_engine: AsyncEngine) -> AsyncIterator[Day]:
    async with db_engine.connect() as conn:
        used = set((await conn.execute(text("SELECT year FROM wrap_editions"))).scalars().all())
    # Below the path's 2100 cap, so `year + 1` is a valid year with no edition.
    year = random.choice([y for y in range(2021, 2100) if y not in used])  # noqa: S311
    start = dt.datetime(1980, 1, 1, tzinfo=dt.UTC) + dt.timedelta(
        days=random.randrange(10_000)  # noqa: S311
    )
    made = Day(f"t_{uuid.uuid4().hex[:12]}", f"t_{uuid.uuid4().hex[:12]}", year, start)
    window = ("--window-start", f"{start:%Y-%m-%d}", "--window-end",
              f"{start + dt.timedelta(days=1):%Y-%m-%d}")  # fmt: skip
    for key, kind, audience in (
        (made.key, "platform", "approved_mentor"),
        (made.letter, "mentor_letter", "held_session"),
    ):
        assert await call(
            db_engine, "create", "--key", key, "--kind", kind, "--year", str(year),
            "--audience", audience, "--design", "v2", *window,
        ) == EXIT_OK  # fmt: skip
    yield made
    async with db_engine.begin() as conn:
        await conn.execute(
            text("DELETE FROM wrap_editions WHERE key IN (:a, :b)"),
            {"a": made.key, "b": made.letter},
        )


async def session_on(
    engine: AsyncEngine, day: Day, mentor: uuid.UUID, mentee: uuid.UUID, **knobs: Any
) -> None:
    """A session on ``day``, requested on it too."""
    made = await add_session(
        engine, mentor, mentee=mentee, starts_at=day.day + dt.timedelta(hours=10), **knobs
    )
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE sessions SET created_at = :at WHERE id = :s"),
            {"at": day.day + dt.timedelta(hours=1), "s": made},
        )


async def a_platform(engine: AsyncEngine, day: Day, *, live: bool = True) -> Day:
    """Four mentors on ``day``: Ada, listed with a photo, living in Ghana;
    Abe, paused, whose photo is blank (so after Ada: photos first); Cleo,
    listed but never approved; and one approved and listed whose first name
    is blank. One mentee, from
    Nigeria aiming for the UK, met them all: five held sessions, one
    cancelled, and a published review of Ada's quoted by the team."""
    tag = uuid.uuid4().hex[:8]
    day.listed = await make_public_mentor(engine, f"listed-{tag}")
    day.paused = await make_public_mentor(engine, f"paused-{tag}", listed=False)
    day.pending = await make_public_mentor(engine, f"pending-{tag}", approved=False)
    day.blank = await make_public_mentor(engine, f"blank-{tag}")
    day.mentee_name = f"Zeb{tag}"
    async with engine.begin() as conn:
        for mentor, name in ((day.paused, "Abe"), (day.pending, "Cleo"), (day.blank, "  ")):
            await conn.execute(
                text("UPDATE users SET first_name = :n WHERE id = :u"), {"n": name, "u": mentor}
            )
        await conn.execute(
            text("INSERT INTO user_profiles (user_id, avatar_url) VALUES (:u, '   ')"),
            {"u": day.paused},
        )
        await conn.execute(
            text(
                "INSERT INTO user_profiles (user_id, avatar_url, current_country_id) VALUES "
                "(:u, 'https://cdn.example.test/ada.png', "
                "(SELECT id FROM countries WHERE code = 'GH'))"
            ),
            {"u": day.listed},
        )
        mentee = await add_user(
            conn, f"wrap-platform-{tag}@example.test", first_name=day.mentee_name,
            last_name="Secret", primary_role="mentee",
        )  # fmt: skip
        await conn.execute(
            text(
                "INSERT INTO user_profiles (user_id, origin_country_id) VALUES "
                "(:u, (SELECT id FROM countries WHERE code = 'NG'))"
            ),
            {"u": mentee},
        )
        await conn.execute(text("INSERT INTO mentee_goals (user_id) VALUES (:u)"), {"u": mentee})
        await conn.execute(
            text(
                "INSERT INTO mentee_goal_countries (user_id, country_id, priority) "
                "SELECT :u, id, 1 FROM countries WHERE code = 'GB'"
            ),
            {"u": mentee},
        )
    await session_on(engine, day, day.listed, mentee, minutes=60)
    await session_on(engine, day, day.listed, mentee, minutes=30)
    await session_on(engine, day, day.paused, mentee, minutes=45)
    await session_on(engine, day, day.pending, mentee, minutes=45)
    await session_on(engine, day, day.blank, mentee, minutes=45)
    await session_on(engine, day, day.listed, mentee, status="cancelled", participant=False)
    async with engine.begin() as conn:
        day.review = str(
            await conn.scalar(
                text(
                    "INSERT INTO reviews (reviewed_by, reviewed_for, communication_rating, "
                    "knowledge_rating, practicality_rating, support_rating, valuable_rating, "
                    "overall_rating, nps_recommend_score, public_review, created_at) "
                    "VALUES (:by, :for_, 3, 3, 3, 3, 3, 5, 9, :w, :at) RETURNING id"
                ),
                {"by": mentee, "for_": day.listed, "w": QUOTE, "at": day.day},
            )
        )
        words = {
            "platform": {
                "wins": 8,
                "wins_line": "Eight futures.",
                "shipped_period": "Aug - Nov 2026",
                "shipped": [{"icon": "calendar_month", "name": "Calendar sync"}],
                "quote_review_ids": [day.review],
            }
        }
        await conn.execute(
            text("UPDATE wrap_editions SET content = CAST(:c AS jsonb) WHERE key = :k"),
            {"c": json.dumps(words), "k": day.letter},
        )
    await move(engine, day.key, *(("preview", "live") if live else ("preview",)))
    return day


def assert_404(response: httpx.Response) -> None:
    assert response.status_code == 404, response.text
    assert response.headers["content-type"].startswith(PROBLEM_JSON)


# --------------------------------------------------------------------------
# In the app
# --------------------------------------------------------------------------


async def test_the_platform_wrap_is_the_platform_s_year_for_a_mentor(
    db_engine: AsyncEngine, day: Day
) -> None:
    await a_platform(db_engine, day)
    assert day.listed is not None
    auth = bearer(await token_for(db_engine, day.listed))

    async with app_client(db_engine) as client:
        response = await client.get(f"{BASE}/{day.key}/platform", headers=auth)

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    body = response.json()
    assert body["edition"]["key"] == day.key
    f = body["figures"]
    assert (f["mentors"], f["mentees"], f["pairs"]) == (4, 1, 4)
    assert (f["sessions"], f["sessions_booked"], f["minutes"]) == (5, 6, 225)
    assert f["avg_session_minutes"] == 45
    assert sum(f["months"]) == 5 and len(f["months"]) == 12 and len(f["weekdays"]) == 7
    assert f["busiest_month"] == day.day.month
    this_year = next(y for y in f["booked_by_year"] if y["year"] == day.day.year)
    assert this_year["sessions_booked"] >= 6 and this_year["sessions"] >= 5
    every_request = sum(y["sessions_booked"] for y in f["booked_by_year"])
    assert f["share_of_all_time_pct"] == round(100 * 6 / every_request)
    assert f["origins"] == [{"code": "NG", "name": f["origins"][0]["name"], "mentees": 1}]
    assert [c["code"] for c in f["destinations"]] == ["GB"]
    assert f["rating"] == {"value": 5.0, "count": 1}
    assert body["mentors"] == [
        {
            "first_name": "Ada",
            "country_code": "GH",
            "country_name": body["mentors"][0]["country_name"],
            "avatar_url": "https://cdn.example.test/ada.png",
        },
        {"first_name": "Abe", "country_code": None, "country_name": None, "avatar_url": None},
        {"first_name": "Cleo", "country_code": None, "country_name": None, "avatar_url": None},
    ]
    assert body["content"] == {
        "wins": 8,
        "wins_line": "Eight futures.",
        "shipped_period": "Aug - Nov 2026",
        "journeys_line": None,
        "shipped": [{"icon": "calendar_month", "name": "Calendar sync"}],
        "quotes": [
            {
                "review_id": day.review,
                "text": QUOTE,
                "first_name": day.mentee_name,
                "recommend_score": 9,
            }
        ],
    }
    assert "Secret" not in response.text


async def test_current_lists_the_platform_edition_only_while_its_switch_is_on(
    db_engine: AsyncEngine, day: Day
) -> None:
    await a_platform(db_engine, day)
    await move(db_engine, day.letter, "preview", "live")
    assert day.listed is not None
    auth = bearer(await token_for(db_engine, day.listed))

    async with app_client(db_engine, mentor_wrap_enabled=False) as client:
        on = (await client.get(f"{BASE}/current", headers=auth)).json()["editions"]
        assert (await client.get(f"{BASE}/{day.key}/platform", headers=auth)).status_code == 200
    async with app_client(db_engine, platform_wrap_enabled=False) as client:
        off = (await client.get(f"{BASE}/current", headers=auth)).json()["editions"]
        assert_404(await client.get(f"{BASE}/{day.key}/platform", headers=auth))
        assert_404(await client.get(f"{BASE}/public/{day.year}"))

    mine = [e for e in on if e["key"] == day.key]
    assert mine and mine[0]["kind"] == "platform" and mine[0]["has_letter"] is False
    assert all(e["kind"] == "platform" for e in on)
    assert all(e["key"] != day.key for e in off)
    assert any(e["key"] == day.letter for e in off)


async def test_a_mentee_neither_sees_nor_reads_the_platform_wrap(
    db_engine: AsyncEngine, day: Day
) -> None:
    await a_platform(db_engine, day)
    async with db_engine.begin() as conn:
        mentee = await add_user(conn, f"wrap-mentee-{uuid.uuid4()}@example.test")
    auth = bearer(await token_for(db_engine, mentee))

    async with app_client(db_engine) as client:
        listed = (await client.get(f"{BASE}/current", headers=auth)).json()["editions"]
        assert_404(await client.get(f"{BASE}/{day.key}/platform", headers=auth))

    assert all(e["key"] != day.key for e in listed)


async def test_the_platform_wrap_switch_on_the_edition_hides_it(
    db_engine: AsyncEngine, day: Day
) -> None:
    await a_platform(db_engine, day)
    assert day.listed is not None
    auth = bearer(await token_for(db_engine, day.listed))
    await switch(db_engine, day.key, "platform_wrap=off")

    async with app_client(db_engine) as client:
        listed = (await client.get(f"{BASE}/current", headers=auth)).json()["editions"]
        assert_404(await client.get(f"{BASE}/{day.key}/platform", headers=auth))
        assert_404(await client.get(f"{BASE}/public/{day.year}"))

    # Never a link to a 404.
    assert all(e["key"] != day.key for e in listed)


@pytest.mark.isolated_db
async def test_an_admin_previews_a_platform_edition_still_in_preview(
    db_engine: AsyncEngine, day: Day
) -> None:
    await a_platform(db_engine, day, live=False)
    assert day.listed is not None
    admin = await an_admin(db_engine)

    mine = bearer(await token_for(db_engine, day.listed))

    async with app_client(db_engine) as client:
        preview = (await start(client, admin, day.listed))["id"]
        seen = await client.get(f"{BASE}/{day.key}/platform", headers=previewing(admin, preview))
        alone = await client.get(f"{BASE}/{day.key}/platform", headers=mine)

    assert seen.status_code == 200, seen.text
    assert seen.json()["edition"]["key"] == day.key
    assert_404(alone)


async def test_a_quote_of_a_mentor_no_longer_public_leaves_the_public_page(
    db_engine: AsyncEngine, day: Day
) -> None:
    await a_platform(db_engine, day)
    assert day.listed is not None
    auth = bearer(await token_for(db_engine, day.listed))
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE mentor_profiles SET listing_status = 'unlisted' WHERE user_id = :u"),
            {"u": day.listed},
        )

    async with app_client(db_engine) as client:
        public = (await client.get(f"{BASE}/public/{day.year}")).json()["content"]["quotes"]
        in_app = await client.get(f"{BASE}/{day.key}/platform", headers=auth)

    assert public == []
    assert [q["review_id"] for q in in_app.json()["content"]["quotes"]] == [day.review]


async def test_a_mentor_whose_profile_is_deleted_is_neither_shown_nor_quoted_anywhere(
    db_engine: AsyncEngine, day: Day
) -> None:
    await a_platform(db_engine, day)
    assert day.paused is not None
    auth = bearer(await token_for(db_engine, day.paused))
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE mentor_profiles SET deleted_at = now() WHERE user_id = :u"),
            {"u": day.listed},
        )

    async with app_client(db_engine) as client:
        in_app = await client.get(f"{BASE}/{day.key}/platform", headers=auth)
        public = await client.get(f"{BASE}/public/{day.year}")

    assert in_app.status_code == public.status_code == 200, in_app.text
    for page in (in_app.json(), public.json()):
        assert page["content"]["quotes"] == []
        assert "Ada" not in [m["first_name"] for m in page["mentors"]]
    # Their sessions still happened: the figures keep them.
    assert in_app.json()["figures"]["sessions"] == 5


async def test_a_letter_edition_is_not_a_platform_page(db_engine: AsyncEngine, day: Day) -> None:
    await a_platform(db_engine, day)
    await move(db_engine, day.letter, "preview", "live")
    assert day.listed is not None
    auth = bearer(await token_for(db_engine, day.listed))

    async with app_client(db_engine) as client:
        assert_404(await client.get(f"{BASE}/{day.letter}/platform", headers=auth))


# --------------------------------------------------------------------------
# The public link
# --------------------------------------------------------------------------


async def test_the_public_page_names_no_reviewer_and_no_paused_mentor(
    db_engine: AsyncEngine, day: Day
) -> None:
    await a_platform(db_engine, day)

    async with app_client(db_engine) as client:
        response = await client.get(f"{BASE}/public/{day.year}")

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "public, max-age=300"
    body = response.json()
    assert body["figures"]["mentors"] == 4
    # Abe is paused, Cleo was never approved; a blank name is never shown.
    assert [m["first_name"] for m in body["mentors"]] == ["Ada"]
    assert body["content"]["quotes"][0]["first_name"] is None
    assert body["content"]["quotes"][0]["text"] == QUOTE
    assert day.mentee_name not in response.text and "Secret" not in response.text


async def test_the_public_link_switched_off_or_in_preview_is_404(
    db_engine: AsyncEngine, day: Day
) -> None:
    await a_platform(db_engine, day)

    async with app_client(db_engine) as client:
        assert (await client.get(f"{BASE}/public/{day.year}")).status_code == 200
        await switch(db_engine, day.key, "platform_public_link=off")
        assert_404(await client.get(f"{BASE}/public/{day.year}"))
        await switch(db_engine, day.key, "platform_public_link=on", "enabled=off")
        assert_404(await client.get(f"{BASE}/public/{day.year}"))
        assert_404(await client.get(f"{BASE}/public/{day.year + 1}"))


async def test_a_preview_edition_is_never_public(db_engine: AsyncEngine, day: Day) -> None:
    await move(db_engine, day.key, "preview")

    async with app_client(db_engine) as client:
        assert_404(await client.get(f"{BASE}/public/{day.year}"))


async def test_the_public_page_is_kept_for_five_minutes_and_spends_no_budget_again(
    db_engine: AsyncEngine, day: Day
) -> None:
    await a_platform(db_engine, day)
    app = build_api_app(
        db_engine,
        None,
        Settings(_env_file=None, platform_wrap_enabled=True, app_base_url=APP),
    )
    # Two pages may be built: the first, and the one after quotes go off.
    app.state.platform_wrap_public_budget = SlidingWindow(2, window_seconds=60.0)

    async with client_for(app) as client:
        first = await client.get(f"{BASE}/public/{day.year}")
        async with db_engine.begin() as conn:
            await conn.execute(
                text("UPDATE reviews SET deleted_at = now() WHERE id = :r"), {"r": day.review}
            )
        again = await client.get(f"{BASE}/public/{day.year}")
        await switch(db_engine, day.key, "quotes=off")
        unquoted = await client.get(f"{BASE}/public/{day.year}")
        await switch(db_engine, day.key, "platform_public_link=off")
        closed = await client.get(f"{BASE}/public/{day.year}")

    assert first.status_code == again.status_code == 200, again.text
    assert again.json() == first.json()
    # A switch is part of what is kept: the next read shows it.
    assert unquoted.status_code == 200, unquoted.text
    assert unquoted.json()["content"]["quotes"] == []
    # The switches are read on every request: a closed link closes at once.
    assert_404(closed)


async def test_a_kept_page_says_only_the_time_it_has_left(
    db_engine: AsyncEngine, day: Day, monkeypatch: pytest.MonkeyPatch
) -> None:
    await a_platform(db_engine, day)
    start_at = dt.datetime(2030, 1, 1, tzinfo=dt.UTC)
    clock = [start_at]
    monkeypatch.setattr(wraps_deps, "_now", lambda: clock[0])

    async with app_client(db_engine) as client:
        fresh = await client.get(f"{BASE}/public/{day.year}")
        clock[0] = start_at + dt.timedelta(seconds=100)
        kept = await client.get(f"{BASE}/public/{day.year}")

    assert fresh.headers["cache-control"] == "public, max-age=300"
    assert kept.headers["cache-control"] == "public, max-age=200"


async def test_past_the_lookup_budget_a_public_read_is_429_before_the_database(
    db_engine: AsyncEngine, day: Day
) -> None:
    await a_platform(db_engine, day)
    app = build_api_app(
        db_engine,
        None,
        Settings(_env_file=None, platform_wrap_enabled=True, app_base_url=APP),
    )
    app.state.platform_wrap_public_lookups = SlidingWindow(1, window_seconds=60.0)

    async with client_for(app) as client:
        assert (await client.get(f"{BASE}/public/{day.year}")).status_code == 200
        # A year with no edition would be 404; refused first, it never looks.
        # Inside the route's `YEARS` (to 2100), whichever year the fixture drew.
        other = day.year - 1 if day.year == 2100 else day.year + 1
        refused = await client.get(f"{BASE}/public/{other}")

    assert refused.status_code == 429, refused.text
    assert int(refused.headers["retry-after"]) >= 1


async def test_the_public_page_s_429_is_documented_with_retry_after(
    openapi_spec: dict[str, Any],
) -> None:
    refused = openapi_spec["paths"][f"{BASE}/public/{{year}}"]["get"]["responses"]["429"]
    assert "Retry-After" in refused["headers"]


async def test_the_public_page_past_its_budget_is_429_with_retry_after(
    db_engine: AsyncEngine, day: Day
) -> None:
    await a_platform(db_engine, day)
    app = build_api_app(
        db_engine,
        None,
        Settings(_env_file=None, platform_wrap_enabled=True, app_base_url=APP),
    )
    app.state.platform_wrap_public_budget = SlidingWindow(1, window_seconds=60.0)

    async with client_for(app) as client:
        assert (await client.get(f"{BASE}/public/{day.year}")).status_code == 200
        app.state.platform_wrap_public_pages = KeptPages()
        refused = await client.get(f"{BASE}/public/{day.year}")

    assert refused.status_code == 429, refused.text
    assert int(refused.headers["retry-after"]) >= 1
