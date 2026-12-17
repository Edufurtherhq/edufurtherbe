"""`/api/v1/wraps`: a mentor's year-end letter, read and written (decision 379).

Each test drives its edition through `scripts/wrap_edition.py` as the team
will, against a mentor with one session held in the edition's window
(`held_in_march`), then reads and writes the letter as that mentor.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from tests.integration.factories import add_session, token_for
from tests.integration.test_api_preview_sessions import an_admin, start
from tests.integration.test_api_preview_swap import assert_read_only, previewing
from tests.integration.test_wrap_edition_script import (  # noqa: F401 - letter_fixture is a fixture
    APP,
    NOW,
    call,
    content_file,
    held_in_march,
    letter_fixture,
    load,
)

from app.core.config import Settings
from app.domain.analytics_events import GEOIP_DISABLE
from app.infra.db.wrap_content import letter_row
from app.infra.db.wrap_editions import edition_by_key
from app.infra.db.wrap_letters import letter_for, patch_state, seal_letter
from app.infra.etl.cli import EXIT_OK
from conftest import PROBLEM_JSON, add_user, bearer, build_api_app, client_for

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

BASE = "/api/v1/wraps"
QUOTE = "Goodness turned my statement of purpose into something I was proud to send."


def app_client(engine: AsyncEngine, **settings: Any) -> httpx.AsyncClient:
    values = {
        "mentor_wrap_enabled": True,
        "app_base_url": APP,
        "preview_as_user_enabled": True,
    } | settings
    return client_for(build_api_app(engine, None, Settings(_env_file=None, **values)))


@pytest_asyncio.fixture
async def client(db_engine: AsyncEngine) -> AsyncIterator[httpx.AsyncClient]:
    async with app_client(db_engine) as c:
        yield c


async def move(engine: AsyncEngine, key: str, *statuses: str) -> None:
    for status in statuses:
        assert await call(engine, "status", "--edition", key, "--to", status) == EXIT_OK


async def switch(engine: AsyncEngine, key: str, *switches: str) -> None:
    assert await call(engine, "set-flag", "--edition", key, *switches) == EXIT_OK


async def a_letter(
    engine: AsyncEngine, tmp_path: Any, key: str, *, live: bool = True, **entry: Any
) -> tuple[uuid.UUID, dict[str, str]]:
    """A letter mentor with words loaded; ``live``: the edition goes live;
    ``wednesdays=3`` gives the week a clear favourite, so the rhythm scene plays."""
    mentor, _ = await held_in_march(
        engine, reviewed=entry.pop("reviewed", None), wednesdays=entry.pop("wednesdays", 1)
    )
    words = entry.pop("words", None)
    raw = content_file(key, mentor, **entry)
    if words is not None:
        raw["mentors"][0]["letter"] = words
    assert await load(engine, tmp_path, key, raw) == EXIT_OK
    if live:
        await move(engine, key, "preview", "live")
    return mentor, bearer(await token_for(engine, mentor))


async def review_of(engine: AsyncEngine, mentor: uuid.UUID) -> str:
    async with engine.connect() as conn:
        return str(
            await conn.scalar(text("SELECT id FROM reviews WHERE reviewed_for = :m"), {"m": mentor})
        )


async def state_rows(engine: AsyncEngine, mentor: uuid.UUID) -> int:
    async with engine.connect() as conn:
        count = await conn.scalar(
            text("SELECT count(*) FROM mentor_wrap_state WHERE mentor_id = :m"), {"m": mentor}
        )
    return int(count or 0)


async def outcomes(engine: AsyncEngine, mentor: uuid.UUID) -> list[tuple[str, dict[str, Any]]]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT event_type, payload FROM outbox_events WHERE destination = 'analytics' "
                "AND entity_id = :m AND event_type LIKE 'wrap_%' ORDER BY created_at, id"
            ),
            {"m": mentor},
        )
    found = [(row.event_type, dict(row.payload["properties"])) for row in rows]
    for _, properties in found:
        assert properties.pop(GEOIP_DISABLE) is True
    return found


def assert_no_letter(response: httpx.Response) -> None:
    assert response.status_code == 404, response.text
    assert response.headers["content-type"].startswith(PROBLEM_JSON)


# --------------------------------------------------------------------------
# Reading
# --------------------------------------------------------------------------


async def test_the_letter_is_the_mentor_s_own_year_in_the_team_s_words(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    # Three Wednesdays: a week with a clear favourite, so the day stamp and
    # the rhythm scene are in (`test_one_session_has_no_favourite_day` below).
    mentor, auth = await a_letter(db_engine, tmp_path, letter, reviewed=QUOTE, wednesdays=3)
    review = await review_of(db_engine, mentor)
    raw = content_file(letter, mentor, quote_review_ids=[review], carousel_quote_review_id=review)
    assert await load(db_engine, tmp_path, letter, raw) == EXIT_OK

    response = await client.get(f"{BASE}/{letter}/me", headers=auth)

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    body = response.json()
    assert body["edition"]["key"] == letter
    assert body["edition"]["flags"]["slide_seconds"] == 6
    assert body["mentor"]["first_name"] == "Goodness"
    assert body["mentor"]["profile_url"].startswith(f"{APP}/mentors/")
    assert "utm_content=carousel" in body["mentor"]["profile_url"]
    assert body["figures"]["minutes"] == 180
    assert body["figures"]["sessions"] == 3
    assert body["scenes"][0] == "envelope"
    assert "reviews" in body["scenes"] and "rating" not in body["scenes"]
    assert "archetype" not in body["scenes"] and "stamps" not in body["scenes"]
    # A light year (3 sessions): the momentum line, not the bars, and its page.
    assert "momentum" in body["scenes"] and "consistency" not in body["scenes"]
    assert "momentum" in body["carousel_pages"]
    assert len(body["figures"]["months"]) == 12 and body["figures"]["busiest_month"] == 3
    assert "rhythm" in body["scenes"] and "rhythm" in body["carousel_pages"]
    assert body["carousel_pages"][0] == "letter"
    assert body["content"]["letter"][1] == "I recommend Goodness."
    assert body["content"]["quotes"] == [
        {
            "review_id": review,
            "text": QUOTE,
            "first_name": body["content"]["quotes"][0]["first_name"],
            "recommend_score": 9,
        }
    ]
    assert body["content"]["quotes"][0]["first_name"].startswith("Zeb")
    assert body["content"]["carousel_quote_review_id"] == review
    assert body["content"]["body_max_words"] == 140
    # Computed by the server (contract v2, 12 Dec).
    assert body["tier"] == "light"
    assert body["content"]["archetype"] is None
    assert [(s["slot"], s["category"], s["key"]) for s in body["content"]["stamps"]] == [
        (1, "joining", "founding_mentor"),
        (2, "activity", "first_light"),
        (3, "day", "midweek_mvp"),
    ]
    assert body["content"]["stamps"][2] == {
        "slot": 3,
        "key": "midweek_mvp",
        "category": "day",
        "name": "Midweek Ally",
        "sub": "Tue\u2013Thu",
        "caption_1": "Right in the middle of a busy week, you made time for someone else's future.",
        "caption_2": None,
        "icon": "star",
    }
    assert body["rules"] == {
        "minutes_guess": True,
        "day_guess": True,
        "month_view": "calendar",
        "mentees_view": "cards",
        "show_all_time_mentees": True,
        "show_all_time_sessions": True,
        "travel": {"route": "lagos_london", "count": 1, "almost": True},
    }
    reviewer = body["content"]["quotes"][0]["first_name"]
    assert reviewer.startswith("Zeb")
    assert body["reviews"] == [
        {
            "id": review,
            "text": QUOTE,
            "stars": 5.0,
            "written_on": "2019-03-20",
            "mentee_first_name": reviewer,
            "recommend_score": 9,
        }
    ]
    figures = body["figures"]
    assert figures["top_pct"] is None and figures["share_pct"] is None
    assert "no_show_sessions" not in figures
    assert figures["session_dates"] == ["2019-03-06", "2019-03-13", "2019-03-20"]
    assert figures["first_session_date"] == "2019-03-06"
    assert figures["top_topic"] is None
    assert [t["key"] for t in figures["topic_options"]] == [
        "document-preparation",
        "interview-preparation",
        "test-preparation",
        "school-program-selection",
        "scholarships-financial-aid",
    ]
    assert QUOTE not in str(figures)
    assert body["state"] == {
        "first_opened_at": None,
        "last_scene_key": None,
        "banner_dismissed": False,
        "goals": None,
        "goals_set_at": None,
        "ps": None,
        "sealed_at": None,
    }


async def test_one_session_has_its_day_page_guess_and_stamp(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    """Owner, 17 Dec: the day page, guess and stamp have no minimum."""
    _, auth = await a_letter(db_engine, tmp_path, letter)

    body = (await client.get(f"{BASE}/{letter}/me", headers=auth)).json()

    assert body["figures"]["sessions"] == 1
    assert "rhythm" in body["scenes"]
    assert body["rules"]["day_guess"] is True
    assert [s["category"] for s in body["content"]["stamps"]] == ["joining", "activity", "day"]


async def test_reading_writes_nothing(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    mentor, auth = await a_letter(db_engine, tmp_path, letter)

    assert (await client.get(f"{BASE}/{letter}/me", headers=auth)).status_code == 200
    assert (await client.get(f"{BASE}/current", headers=auth)).status_code == 200

    assert await state_rows(db_engine, mentor) == 0


async def test_quotes_switched_off_send_none_and_no_carousel_quote(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    mentor, auth = await a_letter(db_engine, tmp_path, letter, reviewed=QUOTE)
    review = await review_of(db_engine, mentor)
    raw = content_file(letter, mentor, quote_review_ids=[review], carousel_quote_review_id=review)
    assert await load(db_engine, tmp_path, letter, raw) == EXIT_OK
    await switch(db_engine, letter, "quotes=off")

    content = (await client.get(f"{BASE}/{letter}/me", headers=auth)).json()["content"]

    assert content["quotes"] == []
    assert content["carousel_quote_review_id"] is None


async def test_a_quote_taken_down_since_is_dropped(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    mentor, auth = await a_letter(db_engine, tmp_path, letter, reviewed=QUOTE)
    review = await review_of(db_engine, mentor)
    raw = content_file(letter, mentor, quote_review_ids=[review], carousel_quote_review_id=review)
    assert await load(db_engine, tmp_path, letter, raw) == EXIT_OK
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE reviews SET deleted_at = now() WHERE id = :r"), {"r": review}
        )

    body = (await client.get(f"{BASE}/{letter}/me", headers=auth)).json()
    content = body["content"]

    assert content["quotes"] == []
    assert content["carousel_quote_review_id"] is None
    assert body["reviews"] == []
    # The picked review gone must not withhold the letter (report, email).
    async with AsyncSession(db_engine) as session:
        edition = await edition_by_key(session, letter)
        assert edition is not None
        row = await letter_row(
            session, edition, mentor, now=dt.datetime.now(dt.UTC), app_base_url=APP
        )
    assert row is not None and row.unfilled == "" and row.shows


async def test_switched_off_every_letter_route_is_404_and_current_lists_nothing(
    db_engine: AsyncEngine, letter: str, tmp_path: Any
) -> None:
    _, auth = await a_letter(db_engine, tmp_path, letter)
    async with app_client(db_engine, mentor_wrap_enabled=False) as client:
        current = await client.get(f"{BASE}/current", headers=auth)
        read = await client.get(f"{BASE}/{letter}/me", headers=auth)
        sealed = await client.post(f"{BASE}/{letter}/me/seal", headers=auth)

    assert current.json() == {"editions": []}
    assert_no_letter(read)
    assert_no_letter(sealed)


async def test_with_no_app_address_wraps_are_off(
    db_engine: AsyncEngine, letter: str, tmp_path: Any
) -> None:
    _, auth = await a_letter(db_engine, tmp_path, letter)
    async with app_client(db_engine, app_base_url=None) as client:
        assert (await client.get(f"{BASE}/current", headers=auth)).json() == {"editions": []}
        assert_no_letter(await client.get(f"{BASE}/{letter}/me", headers=auth))


@pytest.mark.parametrize("statuses", [(), ("preview",)])
async def test_an_edition_not_yet_live_is_no_letter(
    db_engine: AsyncEngine,
    client: httpx.AsyncClient,
    letter: str,
    tmp_path: Any,
    statuses: tuple[str, ...],
) -> None:
    _, auth = await a_letter(db_engine, tmp_path, letter, live=False)
    await move(db_engine, letter, *statuses)

    assert_no_letter(await client.get(f"{BASE}/{letter}/me", headers=auth))
    current = (await client.get(f"{BASE}/current", headers=auth)).json()["editions"]
    assert letter not in [edition["key"] for edition in current]


async def test_an_archived_edition_is_still_read(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    _, auth = await a_letter(db_engine, tmp_path, letter)
    await move(db_engine, letter, "archived")

    assert (await client.get(f"{BASE}/{letter}/me", headers=auth)).status_code == 200


async def test_an_edition_switched_off_is_no_letter(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    _, auth = await a_letter(db_engine, tmp_path, letter)
    await switch(db_engine, letter, "enabled=off")

    assert_no_letter(await client.get(f"{BASE}/{letter}/me", headers=auth))


async def test_an_excluded_mentor_has_no_letter(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    mentor, auth = await a_letter(db_engine, tmp_path, letter)
    assert (
        await call(db_engine, "override", "--edition", letter, "--mentor", str(mentor), "--exclude")
        == EXIT_OK
    )

    assert_no_letter(await client.get(f"{BASE}/{letter}/me", headers=auth))
    assert_no_letter(await client.post(f"{BASE}/{letter}/me/seal", headers=auth))
    current = (await client.get(f"{BASE}/current", headers=auth)).json()["editions"]
    assert [e["has_letter"] for e in current if e["key"] == letter] == [False]


async def test_a_hidden_scene_is_not_played(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    mentor, auth = await a_letter(db_engine, tmp_path, letter)
    hidden = await call(
        db_engine, "override", "--edition", letter, "--mentor", str(mentor), "--hide", "rhythm"
    )
    assert hidden == EXIT_OK

    assert "rhythm" not in (await client.get(f"{BASE}/{letter}/me", headers=auth)).json()["scenes"]


async def test_no_caller_reaches_another_mentor_s_letter(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    owner, _ = await a_letter(db_engine, tmp_path, letter)
    other, _ = await held_in_march(db_engine)
    async with db_engine.begin() as conn:
        outsider = await add_user(conn, f"wrap-out-{uuid.uuid4()}@example.test", first_name="Ada")
    for someone in (other, outsider):
        auth = bearer(await token_for(db_engine, someone))
        assert_no_letter(await client.get(f"{BASE}/{letter}/me", headers=auth))
        assert_no_letter(await client.put(f"{BASE}/{letter}/me/goals", headers=auth, json=GOALS))
        current = (await client.get(f"{BASE}/current", headers=auth)).json()["editions"]
        assert [e["has_letter"] for e in current if e["key"] == letter] == [False]
    assert await state_rows(db_engine, owner) == 0
    assert await state_rows(db_engine, other) == 0


async def test_an_unknown_edition_is_no_letter(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    _, auth = await a_letter(db_engine, tmp_path, letter)

    assert_no_letter(await client.get(f"{BASE}/nope_{uuid.uuid4().hex[:6]}/me", headers=auth))


async def test_a_line_the_live_figures_no_longer_fill_shows_no_letter(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    mentor, auth = await a_letter(
        db_engine, tmp_path, letter, reviewed=QUOTE, words=["Dear all,", "Rated {rating}.", "Yes."]
    )
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE reviews SET deleted_at = now() WHERE reviewed_for = :m"), {"m": mentor}
        )

    assert_no_letter(await client.get(f"{BASE}/{letter}/me", headers=auth))
    current = (await client.get(f"{BASE}/current", headers=auth)).json()["editions"]
    assert [e["has_letter"] for e in current if e["key"] == letter] == [False]


# --------------------------------------------------------------------------
# Home
# --------------------------------------------------------------------------


async def test_current_lists_the_live_edition_with_the_caller_s_letter(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    _, auth = await a_letter(db_engine, tmp_path, letter)
    await switch(db_engine, letter, "entry_banner=on")

    response = await client.get(f"{BASE}/current", headers=auth)

    assert response.headers["cache-control"] == "private, no-store"
    [edition] = [e for e in response.json()["editions"] if e["key"] == letter]
    assert edition["kind"] == "mentor_letter"
    assert edition["has_letter"] is True
    assert (edition["sealed"], edition["sealed_at"], edition["banner_dismissed"]) == (
        False,
        None,
        False,
    )
    assert edition["banner"] == {
        "first_name": "Goodness",
        # One session with no topic: a light year with no archetype to show.
        "archetype_icon": None,
        "archetype_key": None,
        "body": "EduFurther wrote you a letter.",
    }


async def test_the_banner_names_the_letter_s_archetype(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    mentor, auth = await a_letter(db_engine, tmp_path, letter)
    # Ten more sessions make eleven: an active year, which always has an archetype.
    for day in range(7, 17):
        await add_session(
            db_engine, mentor, minutes=60, starts_at=dt.datetime(2019, 3, day, 10, tzinfo=dt.UTC)
        )
    await switch(db_engine, letter, "entry_banner=on")

    archetype = (await client.get(f"{BASE}/{letter}/me", headers=auth)).json()["content"][
        "archetype"
    ]
    current = (await client.get(f"{BASE}/current", headers=auth)).json()["editions"]

    [banner] = [e["banner"] for e in current if e["key"] == letter]
    assert archetype is not None
    assert (banner["archetype_key"], banner["archetype_icon"]) == (
        archetype["key"],
        archetype["icon"],
    )


async def test_with_the_banner_off_current_sends_no_banner(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    _, auth = await a_letter(db_engine, tmp_path, letter)

    current = (await client.get(f"{BASE}/current", headers=auth)).json()["editions"]

    assert [(e["has_letter"], e["banner"]) for e in current if e["key"] == letter] == [(True, None)]


# --------------------------------------------------------------------------
# An admin's preview
# --------------------------------------------------------------------------


@pytest.mark.isolated_db
async def test_an_admin_previews_a_letter_still_in_preview_and_writes_nothing(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    mentor, auth = await a_letter(db_engine, tmp_path, letter, live=False)
    await move(db_engine, letter, "preview")
    admin = await an_admin(db_engine)
    preview = (await start(client, admin, mentor))["id"]
    seen = previewing(admin, preview)

    read = await client.get(f"{BASE}/{letter}/me", headers=seen)
    current = await client.get(f"{BASE}/current", headers=seen)
    sealed = await client.post(f"{BASE}/{letter}/me/seal", headers=seen)

    assert read.status_code == 200, read.text
    assert read.json()["mentor"]["first_name"] == "Goodness"
    assert [e["has_letter"] for e in current.json()["editions"] if e["key"] == letter] == [True]
    assert_read_only(sealed)
    assert await state_rows(db_engine, mentor) == 0
    assert_no_letter(await client.get(f"{BASE}/{letter}/me", headers=auth))


# --------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------

GOALS = {"mentees": 12, "hours": 40, "sessions": 30}


async def test_reaching_a_scene_opens_the_letter_once(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    _, auth = await a_letter(db_engine, tmp_path, letter)
    route = f"{BASE}/{letter}/me/state"

    first = await client.patch(route, headers=auth, json={"last_scene_key": "minutes"})
    again = await client.patch(route, headers=auth, json={"last_scene_key": "reach"})

    assert first.status_code == 200, first.text
    assert first.json()["first_opened_at"] is not None
    assert again.json()["first_opened_at"] == first.json()["first_opened_at"]
    assert again.json()["last_scene_key"] == "reach"
    state = (await client.get(f"{BASE}/{letter}/me", headers=auth)).json()["state"]
    assert state == again.json()


async def test_dismissing_the_banner_does_not_open_the_letter(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    _, auth = await a_letter(db_engine, tmp_path, letter)

    state = await client.patch(
        f"{BASE}/{letter}/me/state", headers=auth, json={"banner_dismissed": True}
    )

    assert (state.json()["banner_dismissed"], state.json()["first_opened_at"]) == (True, None)
    current = (await client.get(f"{BASE}/current", headers=auth)).json()["editions"]
    assert [e["banner_dismissed"] for e in current if e["key"] == letter] == [True]


async def test_quiz_answers_are_kept_for_metrics(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    mentor, auth = await a_letter(db_engine, tmp_path, letter, wednesdays=3)
    route = f"{BASE}/{letter}/me/state"

    # This mentor has no topics, so no topics scene: its answer is refused below.
    for scene, answer in (("minutes", 90), ("rhythm", 3)):
        response = await client.patch(
            route, headers=auth, json={"quiz_answer": {"scene_key": scene, "answer": answer}}
        )
        assert response.status_code == 200, response.text

    async with db_engine.connect() as conn:
        answers = await conn.scalar(
            text("SELECT quiz_answers FROM mentor_wrap_state WHERE mentor_id = :m"), {"m": mentor}
        )
    assert answers == {"minutes": 90, "rhythm": 3}


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"last_scene_key": "nowhere"},
        # A dropped scene is never one a letter plays now.
        {"last_scene_key": "stamps"},
        {"banner_dismissed": False},
        {"quiz_answer": {"scene_key": "reach", "answer": 3}},
        {"quiz_answer": {"scene_key": "rhythm", "answer": 8}},
        {"quiz_answer": {"scene_key": "minutes", "answer": "lots"}},
        {"quiz_answer": {"scene_key": "topics", "answer": "test-prep"}},
        {"sealed_at": "2026-12-18T00:00:00Z"},
    ],
)
async def test_a_state_the_letter_cannot_take_is_422_and_writes_nothing(
    db_engine: AsyncEngine,
    client: httpx.AsyncClient,
    letter: str,
    tmp_path: Any,
    body: dict[str, Any],
) -> None:
    mentor, auth = await a_letter(db_engine, tmp_path, letter, wednesdays=3)

    response = await client.patch(f"{BASE}/{letter}/me/state", headers=auth, json=body)

    assert response.status_code == 422, response.text
    assert await state_rows(db_engine, mentor) == 0


async def test_a_quiz_answer_while_quizzes_are_off_is_422(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    mentor, auth = await a_letter(db_engine, tmp_path, letter, wednesdays=3)
    await switch(db_engine, letter, "quizzes=off")

    response = await client.patch(
        f"{BASE}/{letter}/me/state",
        headers=auth,
        json={"quiz_answer": {"scene_key": "rhythm", "answer": 3}},
    )

    assert response.status_code == 422, response.text
    assert await state_rows(db_engine, mentor) == 0


async def test_goals_fill_the_ps_and_are_queued_each_time(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    mentor, auth = await a_letter(db_engine, tmp_path, letter)
    route = f"{BASE}/{letter}/me/goals"

    first = await client.put(route, headers=auth, json=GOALS)
    again = await client.put(route, headers=auth, json=GOALS | {"sessions": 31})

    assert first.status_code == 200, first.text
    assert first.json()["goals"] == GOALS
    assert first.json()["ps"] == "P.S. 30 sessions in 2027."
    assert again.json()["ps"] == "P.S. 31 sessions in 2027."
    assert again.json()["goals_set_at"] is not None
    assert await outcomes(db_engine, mentor) == [
        ("wrap_goals_set", {"edition": letter}),
        ("wrap_goals_set", {"edition": letter}),
    ]


@pytest.mark.parametrize(
    "goals",
    [
        GOALS | {"mentees": 0},
        GOALS | {"hours": 501},
        GOALS | {"sessions": 1.5},
        {"mentees": 12, "hours": 40},
        GOALS | {"years": 1},
    ],
)
async def test_goals_outside_their_limits_are_422(
    db_engine: AsyncEngine,
    client: httpx.AsyncClient,
    letter: str,
    tmp_path: Any,
    goals: dict[str, Any],
) -> None:
    mentor, auth = await a_letter(db_engine, tmp_path, letter)

    response = await client.put(f"{BASE}/{letter}/me/goals", headers=auth, json=goals)

    assert response.status_code == 422, response.text
    assert await state_rows(db_engine, mentor) == 0
    assert await outcomes(db_engine, mentor) == []


async def test_the_seal_is_set_once_and_locks_the_goals(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    mentor, auth = await a_letter(db_engine, tmp_path, letter)
    await client.put(f"{BASE}/{letter}/me/goals", headers=auth, json=GOALS)
    route = f"{BASE}/{letter}/me/seal"

    first = await client.post(route, headers=auth)
    again = await client.post(route, headers=auth)
    goals = await client.put(f"{BASE}/{letter}/me/goals", headers=auth, json=GOALS | {"hours": 9})

    assert first.status_code == 200, first.text
    assert first.json()["sealed_at"] is not None
    assert again.json() == first.json()
    assert goals.status_code == 409, goals.text
    assert goals.json()["type"] == "/problems/wrap-letter-sealed"
    assert first.json()["goals"] == GOALS
    assert await outcomes(db_engine, mentor) == [
        ("wrap_goals_set", {"edition": letter}),
        ("wrap_letter_sealed", {"edition": letter}),
    ]
    current = (await client.get(f"{BASE}/current", headers=auth)).json()["editions"]
    assert [(e["sealed"], e["sealed_at"]) for e in current if e["key"] == letter] == [
        (True, first.json()["sealed_at"])
    ]


async def test_a_seal_before_any_other_write_is_kept(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    mentor, auth = await a_letter(db_engine, tmp_path, letter)

    sealed = await client.post(f"{BASE}/{letter}/me/seal", headers=auth)

    assert sealed.json()["sealed_at"] is not None
    assert await outcomes(db_engine, mentor) == [("wrap_letter_sealed", {"edition": letter})]


@pytest.mark.parametrize(
    ("switched", "method", "path", "body"),
    [
        ("goals=off", "PUT", "goals", GOALS),
        ("seal=off", "POST", "seal", None),
    ],
)
async def test_a_write_switched_off_is_404(
    db_engine: AsyncEngine,
    client: httpx.AsyncClient,
    letter: str,
    tmp_path: Any,
    switched: str,
    method: str,
    path: str,
    body: dict[str, Any] | None,
) -> None:
    mentor, auth = await a_letter(db_engine, tmp_path, letter)
    await switch(db_engine, letter, switched)

    response = await client.request(method, f"{BASE}/{letter}/me/{path}", headers=auth, json=body)

    assert_no_letter(response)
    assert await state_rows(db_engine, mentor) == 0


GONE = {
    "left": "UPDATE users SET deleted_at = now() "
    "WHERE id = (SELECT reviewed_by FROM reviews WHERE id = :r)",
    "unnamed": "UPDATE users SET first_name = NULL "
    "WHERE id = (SELECT reviewed_by FROM reviews WHERE id = :r)",
}


@pytest.mark.parametrize("gone", sorted(GONE))
async def test_a_quote_whose_reviewer_left_or_has_no_name_is_dropped(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any, gone: str
) -> None:
    mentor, auth = await a_letter(db_engine, tmp_path, letter, reviewed=QUOTE)
    review = await review_of(db_engine, mentor)
    raw = content_file(letter, mentor, quote_review_ids=[review])
    assert await load(db_engine, tmp_path, letter, raw) == EXIT_OK
    async with db_engine.begin() as conn:
        await conn.execute(text(GONE[gone]), {"r": review})

    content = (await client.get(f"{BASE}/{letter}/me", headers=auth)).json()["content"]

    assert content["quotes"] == []


@pytest.mark.parametrize("gone", sorted(GONE))
async def test_a_review_whose_reviewer_left_or_has_no_name_stays_without_a_name(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any, gone: str
) -> None:
    mentor, auth = await a_letter(db_engine, tmp_path, letter, reviewed=QUOTE)
    review = await review_of(db_engine, mentor)
    async with db_engine.begin() as conn:
        await conn.execute(text(GONE[gone]), {"r": review})

    reviews = (await client.get(f"{BASE}/{letter}/me", headers=auth)).json()["reviews"]

    assert [(r["id"], r["text"], r["mentee_first_name"]) for r in reviews] == [
        (review, QUOTE, None)
    ]


async def test_a_scene_hidden_for_the_mentor_is_not_recorded(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    mentor, auth = await a_letter(db_engine, tmp_path, letter)
    hidden = await call(
        db_engine, "override", "--edition", letter, "--mentor", str(mentor), "--hide", "rhythm"
    )
    assert hidden == EXIT_OK
    route = f"{BASE}/{letter}/me/state"

    scene = await client.patch(route, headers=auth, json={"last_scene_key": "rhythm"})
    quiz = await client.patch(
        route, headers=auth, json={"quiz_answer": {"scene_key": "rhythm", "answer": 3}}
    )

    assert (scene.status_code, quiz.status_code) == (422, 422)
    assert await state_rows(db_engine, mentor) == 0


@pytest.mark.isolated_db
async def test_a_seal_made_since_the_letter_was_read_is_answered_sealed(
    db_engine: AsyncEngine, letter: str, tmp_path: Any
) -> None:
    mentor, _ = await a_letter(db_engine, tmp_path, letter)
    async with AsyncSession(db_engine) as opened:
        found = await letter_for(opened, letter, mentor, in_preview=False, now=NOW)
        assert found is not None
        await patch_state(
            opened, found, last_scene_key="minutes", quiz=None, banner_dismissed=False, now=NOW
        )
        await opened.commit()
    async with AsyncSession(db_engine) as stale, AsyncSession(db_engine) as other:
        read = await letter_for(stale, letter, mentor, in_preview=False, now=NOW)
        # The stale session holds the row, unsealed, as a request that read it would.
        assert read is not None and read.state is not None and read.state.sealed_at is None
        mine = await letter_for(other, letter, mentor, in_preview=False, now=NOW)
        assert mine is not None
        sealed_at = (await seal_letter(other, mine, now=NOW)).sealed_at
        await other.commit()

        again = await seal_letter(stale, read, now=NOW)

        assert sealed_at is not None
        assert again.sealed_at == sealed_at


async def test_the_letter_ends_with_the_closings_the_mentor_earns(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    mentor, auth = await a_letter(db_engine, tmp_path, letter)
    raw = content_file(letter, mentor)
    raw["defaults"]["closings"] = {
        "recommend_named": "We call {first_name} {archetype_name}.",
        "recommend": "We recommend {first_name} without reservation.",
    }
    assert await load(db_engine, tmp_path, letter, raw) == EXIT_OK

    body = (await client.get(f"{BASE}/{letter}/me", headers=auth)).json()

    archetype = body["content"]["archetype"]
    expected = (
        "We recommend Goodness without reservation."
        if archetype is None
        else f"We call Goodness {archetype['name'][0].lower()}{archetype['name'][1:]}."
    )
    assert body["content"]["letter"][-1] == expected


async def test_a_one_word_review_is_not_shown_unless_the_team_picks_it(
    db_engine: AsyncEngine, client: httpx.AsyncClient, letter: str, tmp_path: Any
) -> None:
    mentor, auth = await a_letter(db_engine, tmp_path, letter, reviewed="Everything")

    body = (await client.get(f"{BASE}/{letter}/me", headers=auth)).json()

    assert body["reviews"] == [] and "reviews" not in body["scenes"]

    review = await review_of(db_engine, mentor)
    raw = content_file(letter, mentor, quote_review_ids=[review])
    assert await load(db_engine, tmp_path, letter, raw) == EXIT_OK

    body = (await client.get(f"{BASE}/{letter}/me", headers=auth)).json()

    assert [r["id"] for r in body["reviews"]] == [review]
    assert body["reviews"][0]["text"] == "Everything"
    assert "reviews" in body["scenes"]
