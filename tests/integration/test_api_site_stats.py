"""`GET /site/stats`: the platform's numbers for the public site (PRD 36, B1)."""

from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from tests.integration.factories import (
    a_review,
    add_education,
    add_session,
    make_institution,
    make_public_mentor,
)
from tests.integration.helpers.api_admin_analytics_supply import mentee

from app.core.config import Settings
from app.domain.mentor_stats import Window
from app.domain.rate_limits import SlidingWindow
from app.infra.db.demo_seed import DEMO_DOMAIN
from app.infra.db.wrap_platform import platform_year
from conftest import build_api_app, client_for, execute_sql

pytestmark = [pytest.mark.db, pytest.mark.anyio]

URL = "/api/v1/site/stats"
NOTHING = {
    "community_members": 0,
    "mentoring_minutes": 0,
    "sessions_held": 0,
    "mentees_helped": 0,
    "average_rating": None,
    "rating_count": 0,
    "origin_countries": 0,
    "goal_countries": 0,
    "mentor_universities": 0,
    "mentor_countries": 0,
}


async def a_mentee(
    engine: AsyncEngine, *, origin: str = "NG", goals: tuple[str, ...] = (), internal: bool = False
) -> UUID:
    domain = DEMO_DOMAIN if internal else "example.test"
    user = await mentee(engine, countries=goals, email=f"site-{uuid4().hex[:8]}@{domain}")
    await execute_sql(
        engine,
        "INSERT INTO user_profiles (user_id, origin_country_id) "
        "SELECT :u, id FROM countries WHERE code = :c",
        u=user,
        c=origin,
    )
    return user


async def study_in(engine: AsyncEngine, mentor: UUID, country: str) -> None:
    await execute_sql(
        engine,
        "UPDATE mentor_profiles SET primary_study_country_id = "
        "(SELECT id FROM countries WHERE code = :c) WHERE user_id = :u",
        u=mentor,
        c=country,
    )


async def stats(engine: AsyncEngine) -> dict[str, Any]:
    """The figures, from an app of its own so nothing kept answers."""
    async with client_for(build_api_app(engine, None, Settings(_env_file=None))) as client:
        response = await client.get(URL)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    dt.datetime.fromisoformat(body.pop("as_of"))
    return body


async def test_an_empty_platform_answers_zeros(db_engine: AsyncEngine) -> None:
    assert await stats(db_engine) == NOTHING


async def test_every_figure(db_engine: AsyncEngine) -> None:
    ada = await make_public_mentor(db_engine, "site-ada")
    abe = await make_public_mentor(db_engine, "site-abe")
    bristol = await make_institution(db_engine, "Site Bristol")
    leeds = await make_institution(db_engine, "Site Leeds")
    await add_education(db_engine, ada, institution_id=bristol)
    await add_education(db_engine, ada, institution_id=leeds)
    await add_education(db_engine, abe, institution_id=bristol)
    await study_in(db_engine, ada, "GB")
    await study_in(db_engine, abe, "CA")
    zeb = await a_mentee(db_engine, origin="NG", goals=("GB", "CA"))
    yaa = await a_mentee(db_engine, origin="GH", goals=("GB",))
    await a_mentee(db_engine, origin="KE", goals=("DE",))  # never met anyone
    await add_session(db_engine, ada, mentee=zeb, minutes=45)
    await add_session(db_engine, abe, mentee=zeb, minutes=30, days_ago=900)
    await add_session(db_engine, abe, mentee=yaa, minutes=60)
    await add_session(db_engine, abe, mentee=yaa, status="cancelled", participant=False)
    await a_review(db_engine, about=ada, by=zeb, value=5)
    await a_review(db_engine, about=abe, by=zeb, value=5)
    await a_review(db_engine, about=abe, by=yaa, value=4)

    assert await stats(db_engine) == {
        "community_members": 5,
        "mentoring_minutes": 135,
        "sessions_held": 3,
        "mentees_helped": 2,
        "average_rating": 4.7,
        "rating_count": 3,
        "origin_countries": 2,
        "goal_countries": 2,
        "mentor_universities": 2,
        "mentor_countries": 2,
    }


async def test_an_internal_account_changes_no_number(db_engine: AsyncEngine) -> None:
    demo = await make_public_mentor(db_engine, "site-demo", email=f"site-demo@{DEMO_DOMAIN}")
    await add_education(
        db_engine, demo, institution_id=await make_institution(db_engine, "Site Demo School")
    )
    await study_in(db_engine, demo, "FR")
    staff = await a_mentee(db_engine, origin="GH", goals=("GB",), internal=True)
    await add_session(db_engine, demo, mentee=staff)
    await a_review(db_engine, about=demo, by=staff)

    assert await stats(db_engine) == NOTHING


async def test_a_deleted_account_is_not_a_member(db_engine: AsyncEngine) -> None:
    gone = await a_mentee(db_engine)
    await execute_sql(db_engine, "UPDATE users SET deleted_at = now() WHERE id = :u", u=gone)

    assert (await stats(db_engine))["community_members"] == 0


@pytest.mark.parametrize("hidden", [{"approved": False}, {"listed": False}])
async def test_a_mentor_nobody_can_see_adds_no_school_or_country(
    db_engine: AsyncEngine, hidden: dict[str, bool]
) -> None:
    mentor = await make_public_mentor(db_engine, "site-hidden", **hidden)
    await add_education(
        db_engine, mentor, institution_id=await make_institution(db_engine, "Site Hidden School")
    )
    await study_in(db_engine, mentor, "FR")

    found = await stats(db_engine)

    assert (found["mentor_universities"], found["mentor_countries"]) == (0, 0)


async def test_only_catalogue_schools_still_on_the_profile_count(db_engine: AsyncEngine) -> None:
    mentor = await make_public_mentor(db_engine, "site-schools")
    pending = await make_institution(db_engine, "Site Pending", status="pending_review")
    removed = await make_institution(db_engine, "Site Removed")
    await add_education(db_engine, mentor, institution_id=pending)
    await add_education(db_engine, mentor, institution_id=removed, deleted=True)

    assert (await stats(db_engine))["mentor_universities"] == 0


async def test_the_numbers_are_the_wraps_own(db_engine: AsyncEngine) -> None:
    """The site and the Platform wrap cannot disagree about the same sessions."""
    mentor = await make_public_mentor(db_engine, "site-wrap")
    helped = await a_mentee(db_engine, origin="NG", goals=("GB",))
    await add_session(db_engine, mentor, mentee=helped, minutes=50)
    await add_session(db_engine, mentor, mentee=helped, minutes=25, days_ago=400)
    await a_review(db_engine, about=mentor, by=helped, value=4)
    ever = Window(dt.datetime(2000, 1, 1, tzinfo=dt.UTC), dt.datetime.now(dt.UTC))
    async with AsyncSession(db_engine) as session:
        figures, _ = await platform_year(session, ever)

    found = await stats(db_engine)

    assert figures.sessions == 2
    assert figures.rating is not None
    assert (
        found["sessions_held"],
        found["mentoring_minutes"],
        found["mentees_helped"],
        found["average_rating"],
        found["origin_countries"],
        found["goal_countries"],
    ) == (
        figures.sessions,
        figures.minutes,
        figures.mentees,
        figures.rating.value,
        len(figures.origins),
        len(figures.destinations),
    )


async def test_the_numbers_are_kept_ten_minutes(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    first = await api_client.get(URL)
    await a_mentee(db_engine)
    again = await api_client.get(URL)

    assert first.headers["cache-control"] == "public, max-age=600"
    assert again.json() == first.json()


async def test_too_many_reads_are_429(db_engine: AsyncEngine) -> None:
    app = build_api_app(db_engine, None, Settings(_env_file=None))
    app.state.site_reads_budget = SlidingWindow(1, window_seconds=60.0)

    async with client_for(app) as client:
        assert (await client.get(URL)).status_code == 200
        refused = await client.get(URL)

    assert refused.status_code == 429, refused.text
    assert int(refused.headers["retry-after"]) >= 1
