"""`GET /site/reviews`: the quotes the public site shows (PRD 36, B2)."""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import (
    a_named_person,
    a_review,
    a_reviewed_session,
    add_education,
    add_session_type,
    make_institution,
    make_public_mentor,
)

from app.api.deps import site as site_deps
from app.api.deps.public_pages import KeptPages
from app.core.config import Settings
from app.domain.rate_limits import SlidingWindow
from app.infra.db.demo_seed import DEMO_DOMAIN
from conftest import build_api_app, client_for, execute_sql, scalar

pytestmark = [pytest.mark.db, pytest.mark.anyio]

URL = "/api/v1/site/reviews"
WORDS = "She read every draft and told me exactly what to change."


async def an_author(
    engine: AsyncEngine,
    first: str | None = "Racheal",
    last: str | None = "Adeyemi",
    *,
    domain: str = "example.test",
) -> UUID:
    return await a_named_person(engine, f"site-{uuid4().hex[:8]}@{domain}", first=first, last=last)


async def quotes(engine: AsyncEngine, query: str = "", **settings: Any) -> list[dict[str, Any]]:
    """The page, from an app of its own so nothing kept answers."""
    app = build_api_app(engine, None, Settings(_env_file=None, **settings))
    async with client_for(app) as client:
        response = await client.get(f"{URL}{query}")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["next_cursor"] is None
    data: list[dict[str, Any]] = body["data"]
    return data


async def test_a_quote_names_the_mentor_and_only_part_of_the_author(
    db_engine: AsyncEngine,
) -> None:
    mentor = await make_public_mentor(db_engine, "quote-ada")
    await add_education(
        db_engine, mentor, institution_id=await make_institution(db_engine, "Quote Bristol")
    )
    author = await an_author(db_engine)
    await add_session_type(db_engine, mentor, service_offering="document-preparation")
    review = await a_review(db_engine, about=mentor, by=author, words=f"  {WORDS} ")
    await a_reviewed_session(db_engine, review, mentor=mentor, mentee=author)

    (quote,) = await quotes(db_engine)

    handle = quote.pop("mentor_handle")
    topic = quote.pop("topic")
    assert quote == {
        "id": str(review),
        "quote": WORDS,
        "author": "Racheal A.",
        "mentor_first_name": "Ada",
        "mentor_institution": "Quote Bristol",
    }
    async with client_for(build_api_app(db_engine, None, Settings(_env_file=None))) as client:
        assert (await client.get(f"/api/v1/mentors/{handle}")).status_code == 200
    assert topic == await scalar(
        db_engine, "SELECT display_name FROM service_offerings WHERE slug = 'document-preparation'"
    )


@pytest.mark.parametrize("last", [None, "", "  "])
async def test_an_author_with_no_surname_is_a_first_name(
    db_engine: AsyncEngine, last: str | None
) -> None:
    mentor = await make_public_mentor(db_engine, "quote-first")
    await a_review(db_engine, about=mentor, by=await an_author(db_engine, last=last), words=WORDS)

    (quote,) = await quotes(db_engine)

    assert quote["author"] == "Racheal"
    assert (quote["mentor_institution"], quote["topic"]) == (None, None)


@pytest.mark.parametrize(
    ("value", "words", "shown"),
    [
        (5, "x" * 40, True),
        (4, "x" * 320, True),
        (3, WORDS, False),
        (5, "x" * 39, False),
        (5, "x" * 321, False),
        (5, " " * 40 + "Kind.", False),
    ],
)
async def test_only_a_warm_quote_of_the_right_length(
    db_engine: AsyncEngine, value: int, words: str, shown: bool
) -> None:
    mentor = await make_public_mentor(db_engine, "quote-size")
    author = await an_author(db_engine)
    await a_review(db_engine, about=mentor, by=author, value=value, words=words)

    assert bool(await quotes(db_engine)) is shown


async def test_the_stars_outrank_the_older_rating(db_engine: AsyncEngine) -> None:
    mentor = await make_public_mentor(db_engine, "quote-stars")
    review = await a_review(db_engine, about=mentor, by=await an_author(db_engine), words=WORDS)
    await execute_sql(db_engine, "UPDATE reviews SET overall_rating = 3 WHERE id = :r", r=review)

    assert await quotes(db_engine) == []


@pytest.mark.parametrize("hidden", [{"approved": False}, {"listed": False}])
async def test_a_mentor_nobody_can_open_is_not_quoted_about(
    db_engine: AsyncEngine, hidden: dict[str, bool]
) -> None:
    mentor = await make_public_mentor(db_engine, "quote-hidden", **hidden)
    await a_review(db_engine, about=mentor, by=await an_author(db_engine), words=WORDS)

    assert await quotes(db_engine) == []


@pytest.mark.parametrize(
    "gone",
    [
        "UPDATE users SET deleted_at = now() WHERE id = :author",
        "UPDATE users SET first_name = ' ' WHERE id = :author",
        "UPDATE users SET first_name = ' ' WHERE id = :mentor",
        "UPDATE reviews SET deleted_at = now() WHERE id = :review",
    ],
)
async def test_a_quote_goes_with_its_review_or_its_names(db_engine: AsyncEngine, gone: str) -> None:
    mentor = await make_public_mentor(db_engine, "quote-gone")
    author = await an_author(db_engine)
    review = await a_review(db_engine, about=mentor, by=author, words=WORDS)
    assert len(await quotes(db_engine)) == 1
    ids = {"author": author, "mentor": mentor, "review": review}
    (name,) = [n for n in ids if f":{n}" in gone]

    await execute_sql(db_engine, gone, {name: ids[name]})

    assert await quotes(db_engine) == []


@pytest.mark.parametrize(("author_at", "mentor_at"), [(True, False), (False, True)])
async def test_an_internal_account_is_never_quoted(
    db_engine: AsyncEngine, author_at: bool, mentor_at: bool
) -> None:
    domains = {True: DEMO_DOMAIN, False: "example.test"}
    mentor = await make_public_mentor(
        db_engine, "quote-demo", email=f"quote-demo@{domains[mentor_at]}"
    )
    author = await an_author(db_engine, domain=domains[author_at])
    await a_review(db_engine, about=mentor, by=author, words=WORDS)

    assert await quotes(db_engine) == []


async def test_newest_first_and_limit_cuts_the_tail(db_engine: AsyncEngine) -> None:
    mentor = await make_public_mentor(db_engine, "quote-many")
    ids = []
    for days in (3, 1, 2):
        review = await a_review(db_engine, about=mentor, by=await an_author(db_engine), words=WORDS)
        await execute_sql(
            db_engine,
            "UPDATE reviews SET created_at = now() - make_interval(days => :d) WHERE id = :r",
            d=days,
            r=review,
        )
        ids.append(str(review))
    newest = [ids[1], ids[2], ids[0]]

    assert [q["id"] for q in await quotes(db_engine)] == newest
    assert [q["id"] for q in await quotes(db_engine, "?limit=2")] == newest[:2]


async def test_quotes_written_at_one_moment_keep_one_order(db_engine: AsyncEngine) -> None:
    mentor = await make_public_mentor(db_engine, "quote-tied")
    ids = [
        str(await a_review(db_engine, about=mentor, by=await an_author(db_engine), words=WORDS))
        for _ in range(4)
    ]
    # Rewritten in another order, so the rows' place on disk cannot answer.
    for review in (ids[2], ids[0], ids[3], ids[1]):
        await execute_sql(
            db_engine, "UPDATE reviews SET created_at = '2026-01-01' WHERE id = :r", r=review
        )

    assert [q["id"] for q in await quotes(db_engine)] == sorted(ids, reverse=True)


async def test_a_hidden_id_is_left_out_and_stays_on_the_profile(db_engine: AsyncEngine) -> None:
    mentor = await make_public_mentor(db_engine, "quote-hide")
    kept = await a_review(db_engine, about=mentor, by=await an_author(db_engine), words=WORDS)
    hidden = await a_review(db_engine, about=mentor, by=await an_author(db_engine), words=WORDS)

    found = await quotes(db_engine, site_review_hidden_ids=f"{hidden}, {uuid4()}")

    assert [q["id"] for q in found] == [str(kept)]
    async with client_for(build_api_app(db_engine, None, Settings(_env_file=None))) as client:
        profile = await client.get(f"/api/v1/mentors/{mentor}/reviews")
    assert str(hidden) in profile.text


@pytest.mark.parametrize(("limit", "ok"), [(0, False), (1, True), (40, True), (41, False)])
async def test_limit_bounds(api_client: httpx.AsyncClient, limit: int, ok: bool) -> None:
    response = await api_client.get(f"{URL}?limit={limit}")
    assert (response.status_code == 200) is ok, response.text


async def test_the_quotes_are_kept_and_every_limit_is_cut_from_one_copy(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor = await make_public_mentor(db_engine, "quote-kept")
    for _ in range(2):
        await a_review(db_engine, about=mentor, by=await an_author(db_engine), words=WORDS)
    one = await api_client.get(f"{URL}?limit=1")
    await a_review(db_engine, about=mentor, by=await an_author(db_engine), words=WORDS)
    both = await api_client.get(URL)

    assert one.headers["cache-control"] == "public, max-age=600"
    assert len(one.json()["data"]) == 1
    assert len(both.json()["data"]) == 2


async def test_past_the_budget_a_read_is_429_and_reads_nothing(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = build_api_app(db_engine, None, Settings(_env_file=None))
    app.state.site_reads_budget = SlidingWindow(1, window_seconds=60.0)

    async def never(*_: object, **__: object) -> list[dict[str, Any]]:
        raise AssertionError("read past the budget")

    async with client_for(app) as client:
        assert (await client.get(URL)).status_code == 200
        app.state.site_pages = KeptPages()
        monkeypatch.setattr(site_deps, "site_reviews", never)
        refused = await client.get(URL)

    assert refused.status_code == 429, refused.text
