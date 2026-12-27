"""`GET /mentors?country=`: mentors by where they studied (PRD 36, B3)."""

from __future__ import annotations

from uuid import UUID

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import make_bookable_mentor, make_public_mentor, set_origin
from tests.integration.helpers.api_mentor_search import give_offering, set_headline, walk
from tests.integration.helpers.api_mentors import set_study_country
from tests.integration.helpers.api_mentors_personalised import a_mentee, listed

pytestmark = [pytest.mark.db, pytest.mark.anyio]

URL = "/api/v1/mentors"
TESTS = "test-preparation"


async def studied_in(engine: AsyncEngine, tag: str, code: str) -> UUID:
    mentor = await make_bookable_mentor(engine, tag)
    await set_study_country(engine, mentor, code)
    return mentor


async def found(client: httpx.AsyncClient, query: str) -> set[str]:
    """Every mentor listed, having checked that `total` counted the same ones."""
    total, seen = await walk(client, query)
    assert total == len(seen) == len(set(seen))
    return set(seen)


async def test_a_country_lists_only_mentors_who_studied_there(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    britain = await studied_in(db_engine, "country-gb", "GB")
    canada = await studied_in(db_engine, "country-ca", "CA")
    await studied_in(db_engine, "country-us", "US")
    unset = await make_public_mentor(db_engine, "country-unset")
    await set_origin(db_engine, unset, "GB")  # from there, but did not study there

    assert await found(api_client, "country=GB") == {str(britain)}
    assert await found(api_client, "country=GB&country=CA&country=GB") == {
        str(britain),
        str(canada),
    }
    assert await found(api_client, "country=DE") == set()
    assert str(unset) in await found(api_client, "country=")


async def test_it_combines_with_every_other_filter(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    both = await studied_in(db_engine, "country-both", "GB")
    there = await studied_in(db_engine, "country-there", "GB")
    elsewhere = await studied_in(db_engine, "country-elsewhere", "CA")
    for mentor in (both, elsewhere):
        await give_offering(db_engine, mentor, TESTS)
        await set_headline(db_engine, mentor, "Chemistry tutor")

    assert await found(api_client, "country=GB") == {str(both), str(there)}
    assert await found(api_client, f"country=GB&offering={TESTS}") == {str(both)}
    assert await found(api_client, "country=GB&q=chemistry") == {str(both)}
    # Nobody has a stored free time, so nobody is free soon.
    assert await found(api_client, "country=GB&available_within_days=7") == set()


async def test_the_goal_ranking_is_narrowed_too(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    britain = await studied_in(db_engine, "country-goal-gb", "GB")
    canada = await studied_in(db_engine, "country-goal-ca", "CA")
    for mentor in (britain, canada):
        await give_offering(db_engine, mentor, TESTS)
    _, headers = await a_mentee(db_engine, "country-goal", goals=(TESTS,))

    assert await listed(api_client, headers, "&country=CA") == [str(canada)]


@pytest.mark.parametrize("code", ["XX", "gb", "GBR", "United Kingdom"])
async def test_an_unknown_code_is_refused_by_name(api_client: httpx.AsyncClient, code: str) -> None:
    response = await api_client.get(URL, params={"country": ["GB", code]})

    assert response.status_code == 422
    assert f"unknown country: {code}" in response.text


async def test_the_number_of_countries_is_bounded(api_client: httpx.AsyncClient) -> None:
    ten = "&".join(["country=GB"] * 10)

    assert (await api_client.get(f"{URL}?{ten}")).status_code == 200
    assert (await api_client.get(f"{URL}?{ten}&country=GB")).status_code == 422


async def test_every_catalogue_country_is_one_the_filter_accepts(
    api_client: httpx.AsyncClient,
) -> None:
    catalogue = await api_client.get("/api/v1/catalog/countries", params={"limit": 300})
    codes = [row["code"] for row in catalogue.json()["data"]]
    assert len(codes) > 100

    for start in range(0, len(codes), 10):
        response = await api_client.get(URL, params={"country": codes[start : start + 10]})
        assert response.status_code == 200, response.text
