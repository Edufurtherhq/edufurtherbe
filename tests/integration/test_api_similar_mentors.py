"""`GET /mentors/{handle}/similar` — a few mentors who give the same help.

Similar means **shares a service offering**: the closed six-row taxonomy is the
axis matching already runs on. Candidates are exactly who discovery lists —
public and bookable — so a "similar" card never links to a profile a stranger
cannot open or a mentor nobody can book.

**The mentor asked about may be hidden** (owner, 2026-09-29): a visitor who
opens a pending, unlisted or unbookable mentor's link is offered similar live
mentors instead of a bare 404. The profile itself stays a 404. A handle that is
nobody is an empty list, never a 404, so this endpoint cannot say which hidden
mentors exist.
"""

from __future__ import annotations

from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import (
    add_completed_sessions,
    make_bookable_mentor,
    make_public_mentor,
    mark_open,
    token_for,
)
from tests.integration.helpers.api_booking import a_mentee
from tests.integration.helpers.api_mentor_search import give_offering

from app.domain.similar import SIMILAR_LIMIT
from conftest import api_token, bearer

pytestmark = [pytest.mark.db, pytest.mark.anyio]

TEST_PREP = "test-preparation"  # sort_order 10
DOCS = "document-preparation"  # 20
SCHOOLS = "school-selection"  # 30
INTERVIEWS = "interview-preparation"  # 60


def url(handle: object) -> str:
    return f"/api/v1/mentors/{handle}/similar"


async def mentor_with(engine: AsyncEngine, tag: str, *slugs: str, bookable: bool = True) -> UUID:
    make = make_bookable_mentor if bookable else make_public_mentor
    mentor = await make(engine, tag)
    for slug in slugs:
        await give_offering(engine, mentor, slug)
    return mentor


def ids(body: dict[str, object]) -> list[str]:
    return [card["id"] for card in body["data"]]  # type: ignore[attr-defined]


async def test_mentors_sharing_an_offering_are_similar(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    me = await mentor_with(db_engine, "me", TEST_PREP)
    alike = await mentor_with(db_engine, "alike", TEST_PREP)
    await mentor_with(db_engine, "unlike", INTERVIEWS)

    response = await api_client.get(url(me))

    assert response.status_code == 200
    body = response.json()
    assert ids(body) == [str(alike)]
    card = body["data"][0]
    assert card["shared_offering"] == {"slug": TEST_PREP, "display_name": "Test preparation"}
    # A full discovery card, not a stub.
    assert {"first_name", "offerings", "next_available_state", "review_count"} <= set(card)
    assert body["next_cursor"] is None


async def test_the_mentor_is_never_similar_to_themself(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    me = await mentor_with(db_engine, "self", TEST_PREP)

    body = (await api_client.get(url(me))).json()

    assert body["data"] == []


async def test_only_visible_mentors_are_suggested(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Discovery's own predicate: a suggestion that 404s is worse than none. One
    not taking bookings is visible (#219) and says so on its card."""
    me = await mentor_with(db_engine, "gate-me", TEST_PREP)
    shown = await mentor_with(db_engine, "gate-shown", TEST_PREP)
    idle = await mentor_with(db_engine, "gate-unbookable", TEST_PREP, bookable=False)
    hidden = await mentor_with(db_engine, "gate-hidden", TEST_PREP)
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE mentor_profiles SET listing_status = 'unlisted' WHERE user_id = :u"),
            {"u": hidden},
        )

    body = (await api_client.get(url(me))).json()

    assert sorted(ids(body)) == sorted([str(shown), str(idle)])
    taking = {card["id"]: card["taking_bookings"] for card in body["data"]}  # type: ignore[attr-defined]
    assert taking == {str(shown): True, str(idle): False}


async def test_more_shared_offerings_rank_first(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    me = await mentor_with(db_engine, "rank-me", TEST_PREP, DOCS, SCHOOLS)
    one = await mentor_with(db_engine, "rank-one", TEST_PREP)
    three = await mentor_with(db_engine, "rank-three", TEST_PREP, DOCS, SCHOOLS)
    two = await mentor_with(db_engine, "rank-two", DOCS, SCHOOLS)

    body = (await api_client.get(url(me))).json()

    assert ids(body) == [str(three), str(two), str(one)]


async def test_a_mentor_with_an_open_time_ranks_first(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The PRD's leading key (Mentor Profile, 21 Oct): a suggestion the visitor
    can book from its card beats one that shares more offerings."""
    me = await mentor_with(db_engine, "open-me", TEST_PREP, DOCS)
    closer = await mentor_with(db_engine, "open-closer", TEST_PREP, DOCS)
    bookable = await mentor_with(db_engine, "open-bookable", TEST_PREP)
    await mark_open(db_engine, bookable)

    body = (await api_client.get(url(me))).json()

    assert ids(body) == [str(bookable), str(closer)]
    states = [card["next_available_state"] for card in body["data"]]  # type: ignore[attr-defined]
    assert states[0] == "open"


async def test_an_open_time_only_counts_for_a_mentor_taking_bookings(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """A left-over fresh time on a mentor nobody can book reads `none` on the
    card, so it must not lift them above a bookable mentor with no time yet:
    the sort key is the gated state."""
    me = await mentor_with(db_engine, "gate-me", TEST_PREP, DOCS)
    bookable = await mentor_with(db_engine, "gate-bookable", TEST_PREP)
    stale = await mentor_with(db_engine, "gate-stale", TEST_PREP, DOCS, bookable=False)
    await mark_open(db_engine, stale)

    body = (await api_client.get(url(me))).json()

    assert ids(body) == [str(bookable), str(stale)]


async def test_a_bookable_mentor_ranks_before_one_not_taking_bookings(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """With no open time either way, taking bookings comes before sharing more
    offerings, as on Explore (#220): the card a visitor can act on first."""
    me = await mentor_with(db_engine, "book-me", TEST_PREP, DOCS)
    idle = await mentor_with(db_engine, "book-idle", TEST_PREP, DOCS, bookable=False)
    bookable = await mentor_with(db_engine, "book-yes", TEST_PREP)

    body = (await api_client.get(url(me))).json()

    assert ids(body) == [str(bookable), str(idle)]


async def test_a_tie_goes_to_the_mentor_with_more_delivered_sessions(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    me = await mentor_with(db_engine, "tie-me", TEST_PREP)
    # Proven first, so the final newest-first tie-break would favour `quiet`:
    # only the delivered-sessions rule can put `proven` ahead.
    proven = await mentor_with(db_engine, "tie-proven", TEST_PREP)
    quiet = await mentor_with(db_engine, "tie-quiet", TEST_PREP)
    await add_completed_sessions(db_engine, proven, 3)

    body = (await api_client.get(url(me))).json()

    assert ids(body) == [str(proven), str(quiet)]


async def test_at_most_the_limit_are_suggested(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    me = await mentor_with(db_engine, "cap-me", TEST_PREP)
    for n in range(SIMILAR_LIMIT + 1):
        await mentor_with(db_engine, f"cap-{n}", TEST_PREP)

    body = (await api_client.get(url(me))).json()

    assert len(body["data"]) == SIMILAR_LIMIT == 5


async def test_the_shared_offering_is_the_first_in_platform_order(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Both share interviews and documents; documents sorts first on the
    platform's own order, so that is the reason shown."""
    me = await mentor_with(db_engine, "order-me", INTERVIEWS, DOCS)
    await mentor_with(db_engine, "order-other", INTERVIEWS, DOCS, TEST_PREP)

    card = (await api_client.get(url(me))).json()["data"][0]

    assert card["shared_offering"]["slug"] == DOCS


async def test_a_mentor_with_no_offerings_has_no_similar_mentors(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    me = await mentor_with(db_engine, "bare-me")
    await mentor_with(db_engine, "bare-other", TEST_PREP)

    response = await api_client.get(url(me))

    assert response.status_code == 200
    assert response.json()["data"] == []


async def auth_of(engine: AsyncEngine, user: UUID) -> dict[str, str]:
    return bearer(await token_for(engine, user))


@pytest.mark.parametrize(
    "hidden",
    [
        pytest.param({"approved": False}, id="pending"),
        pytest.param({"listed": False}, id="unlisted"),
    ],
)
async def test_a_hidden_mentor_still_gets_suggestions(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, hidden: dict[str, bool]
) -> None:
    """The profile is a 404, and the page offers similar live mentors instead."""
    tag = f"hidden-{next(iter(hidden), 'unbookable')}"
    me = await make_public_mentor(db_engine, tag, slug=tag, **hidden)
    await give_offering(db_engine, me, TEST_PREP)
    other = await mentor_with(db_engine, f"{tag}-other", TEST_PREP)

    response = await api_client.get(url(tag))

    assert (await api_client.get(f"/api/v1/mentors/{tag}")).status_code == 404
    assert response.status_code == 200
    assert ids(response.json()) == [str(other)]


async def test_every_viewer_gets_the_same_suggestions_for_a_hidden_mentor(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Anonymous, another mentor, the owner: one answer, so it stays shareable."""
    me = await make_public_mentor(db_engine, "hidden-viewers", approved=False)
    await give_offering(db_engine, me, TEST_PREP)
    other = await mentor_with(db_engine, "hidden-viewers-other", TEST_PREP)
    another_mentor = await mentor_with(db_engine, "hidden-viewers-mentor")

    anonymous = await api_client.get(url(me))
    as_mentor = await api_client.get(url(me), headers=await auth_of(db_engine, another_mentor))
    as_owner = await api_client.get(url(me), headers=await auth_of(db_engine, me))

    for response in (anonymous, as_mentor, as_owner):
        assert response.status_code == 200
        assert ids(response.json()) == [str(other)]
    assert anonymous.headers["cache-control"] == "public, max-age=60"


async def test_a_handle_that_is_no_mentor_is_an_empty_list(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Never a 404: telling "nobody" apart from "hidden" would say who exists.
    A deleted mentor counts as nobody, even with an offering someone shares."""
    await mentor_with(db_engine, "nobody-other", TEST_PREP)
    deleted_profile = await mentor_with(db_engine, "nobody-deleted-profile", TEST_PREP)
    deleted_account = await mentor_with(db_engine, "nobody-deleted-account", TEST_PREP)
    mentee, _ = await a_mentee(db_engine, "nobody-mentee")
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE mentor_profiles SET deleted_at = now() WHERE user_id = :u"),
            {"u": deleted_profile},
        )
        await conn.execute(
            text("UPDATE users SET deleted_at = now() WHERE id = :u"), {"u": deleted_account}
        )

    for handle in (uuid4(), "no-such-mentor", mentee, deleted_profile, deleted_account):
        response = await api_client.get(url(handle))
        assert response.status_code == 200, handle
        assert response.json() == {"data": [], "next_cursor": None}


async def test_the_list_is_shared_cacheable_unless_a_token_came(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    me = await mentor_with(db_engine, "cache-me", TEST_PREP)

    anonymous = await api_client.get(url(me))
    signed_in = await api_client.get(url(me), headers=bearer(api_token(uuid4())))

    assert anonymous.headers["cache-control"] == "public, max-age=60"
    assert "authorization" in anonymous.headers["vary"].lower()
    assert signed_in.headers["cache-control"] == "private"
