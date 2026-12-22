"""Mentor discovery — the endpoint that hands out the ids the others need.

**Three things must be true at once for a mentor to appear**: public, offering
something with a duration, and having declared hours. Each refusal test builds a
mentor who appears and then removes exactly one, because a test that omits two
things proves neither.

Paging is *walked* rather than reasoned about. This is the first list ordered by
id — ADR 0016's base case — and the cursor is `mentor_profiles.id`, which is not
the `id` in the row. A cursor built from the visible id would page through a
different sequence and look almost right.
"""

from __future__ import annotations

import base64
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import (
    add_availability,
    add_education,
    add_session_type,
    make_bookable_mentor,
    make_public_mentor,
)
from tests.integration.helpers.api_mentor_search import URL, give_offering, set_headline, walk

from app.api.schemas import common
from app.api.schemas.common import MAX_SEARCH_OFFSET
from conftest import add_user

pytestmark = [pytest.mark.db, pytest.mark.anyio]


async def ids(client: httpx.AsyncClient, url: str = URL) -> list[str]:
    response = await client.get(url)
    assert response.status_code == 200, response.text
    return [row["id"] for row in response.json()["data"]]


async def card(client: httpx.AsyncClient, mentor: UUID, url: str = URL) -> dict[str, Any]:
    """The mentor's card on the first page — present, or the test fails."""
    response = await client.get(url)
    assert response.status_code == 200, response.text
    found = [row for row in response.json()["data"] if row["id"] == str(mentor)]
    assert found, "a listed mentor is missing from Explore (#219)"
    return dict(found[0])


# --------------------------------------------------------------------------
# Who appears
# --------------------------------------------------------------------------


async def test_a_bookable_mentor_is_listed_without_a_token(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor = await make_bookable_mentor(db_engine, "listed")

    response = await api_client.get(URL)

    assert response.status_code == 200
    body = response.json()
    assert str(mentor) in [row["id"] for row in body["data"]]
    row = next(r for r in body["data"] if r["id"] == str(mentor))
    assert row["first_name"] == "Ada"
    assert row["headline"] == "M"


async def test_the_card_carries_the_offerings_a_mentee_matches_on(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """`sort_order`, and batched — one query for the whole page, not one each."""
    mentor = await make_bookable_mentor(db_engine, "offerings")
    await give_offering(db_engine, mentor, "interview-preparation")  # sort_order 60
    await give_offering(db_engine, mentor, "test-preparation")  # sort_order 10

    body = (await api_client.get(URL)).json()
    row = next(r for r in body["data"] if r["id"] == str(mentor))

    assert [o["slug"] for o in row["offerings"]] == [
        "test-preparation",
        "interview-preparation",
    ]


async def test_a_mentor_with_no_user_profile_row_is_still_listed(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Outer join. An inner one would make every mentor who never wrote a bio
    unfindable, while their profile page works perfectly."""
    mentor = await make_bookable_mentor(db_engine, "no-profile-row")

    listed = await ids(api_client)

    assert str(mentor) in listed


async def test_a_mentor_with_no_offerings_claimed_is_still_listed(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Service offerings are **not** part of `mentor_is_bookable()`.

    A mentor who has claimed none is genuinely bookable — they simply match no
    service filter and show an empty taxonomy. Hiding a working mentor over a
    missing tag would be the wrong trade.
    """
    mentor = await make_bookable_mentor(db_engine, "untagged")

    body = (await api_client.get(URL)).json()
    row = next(r for r in body["data"] if r["id"] == str(mentor))

    assert row["offerings"] == []


# --------------------------------------------------------------------------
# Who does not — one missing thing at a time
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reason", "knob"),
    [("unlisted", {"listed": False}), ("unapproved", {"approved": False})],
)
async def test_a_mentor_who_is_not_public_is_absent(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, reason: str, knob: dict
) -> None:
    mentor = await make_bookable_mentor(db_engine, f"absent-{reason}", **knob)

    assert str(mentor) not in await ids(api_client)


@pytest.mark.parametrize("table", ["mentor_profiles", "users"])
async def test_a_soft_deleted_mentor_is_absent(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, table: str
) -> None:
    """Two soft deletes on two tables, both of which shipped as bugs elsewhere."""
    mentor = await make_bookable_mentor(db_engine, f"absent-deleted-{table.replace('_', '-')}")
    statement = {
        "mentor_profiles": "UPDATE mentor_profiles SET deleted_at = now() WHERE user_id = :u",
        "users": "UPDATE users SET deleted_at = now() WHERE id = :u",
    }[table]
    async with db_engine.begin() as conn:
        await conn.execute(text(statement), {"u": mentor})

    assert str(mentor) not in await ids(api_client)


# **Listed, but not taking bookings** (#219, amending #192): each is still on
# Explore, and its card says it cannot be booked rather than disappearing.


async def test_a_mentor_with_no_session_type_is_listed_not_taking_bookings(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor = await make_public_mentor(db_engine, "no-type")
    await add_availability(db_engine, mentor)

    found = await card(api_client, mentor)

    assert found["taking_bookings"] is False
    assert found["next_available_state"] == "none"


async def test_a_mentor_whose_offering_has_no_booking_config_is_not_taking_bookings(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """A session type without a config has no duration, so it has no slot length.
    The offering exists and still cannot be booked."""
    mentor = await make_public_mentor(db_engine, "no-config")
    await add_session_type(db_engine, mentor, config=False)
    await add_availability(db_engine, mentor)

    assert (await card(api_client, mentor))["taking_bookings"] is False


@pytest.mark.parametrize("how", ["none", "inactive", "deleted"])
async def test_a_mentor_with_no_live_hours_is_not_taking_bookings(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, how: str
) -> None:
    """Rules are *recurring weekly*, so having none does not mean "nothing free
    this week" — it means no slot will ever be generated until they act."""
    mentor = await make_public_mentor(db_engine, f"no-hours-{how}")
    await add_session_type(db_engine, mentor)
    if how == "inactive":
        await add_availability(db_engine, mentor, active=False)
    elif how == "deleted":
        await add_availability(db_engine, mentor, deleted=True)

    assert (await card(api_client, mentor))["taking_bookings"] is False


@pytest.mark.parametrize("how", ["inactive", "deleted"])
async def test_a_mentor_whose_only_offering_is_gone_is_not_taking_bookings(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, how: str
) -> None:
    mentor = await make_public_mentor(db_engine, f"dead-type-{how}")
    await add_session_type(db_engine, mentor, active=how != "inactive", deleted=how == "deleted")
    await add_availability(db_engine, mentor)

    assert (await card(api_client, mentor))["taking_bookings"] is False


async def test_a_bookable_mentor_is_taking_bookings(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor = await make_bookable_mentor(db_engine, "taking")

    assert (await card(api_client, mentor))["taking_bookings"] is True


# --------------------------------------------------------------------------
# Paging
# --------------------------------------------------------------------------


async def test_paging_returns_every_mentor_exactly_once(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Walked, not reasoned about.

    The cursor is `mentor_profiles.id` and the row's `id` is the **user** — two
    different values. Building the cursor from the visible one would page through
    a different sequence and lose or repeat rows at each boundary, while still
    looking plausible on page one.
    """
    expected = {str(await make_bookable_mentor(db_engine, f"page-{n}")) for n in range(3)}

    seen: list[str] = []
    url: str | None = f"{URL}?limit=1"
    for _ in range(5):  # bounded: a cursor that never advances fails rather than hangs
        assert url is not None
        response = await api_client.get(url)
        assert response.status_code == 200
        body = response.json()
        seen.extend(row["id"] for row in body["data"])
        if body["next_cursor"] is None:
            url = None
            break
        url = f"{URL}?limit=1&cursor={body['next_cursor']}"

    assert url is None, "paging never terminated"
    assert len(seen) == len(set(seen)), "a mentor appeared on two pages"
    assert set(seen) == expected


async def test_a_malformed_cursor_is_a_client_error(api_client: httpx.AsyncClient) -> None:
    assert (await api_client.get(f"{URL}?cursor=not-a-cursor")).status_code == 422


# --------------------------------------------------------------------------
# The chain this endpoint exists to start
# --------------------------------------------------------------------------


async def test_an_id_from_the_list_resolves_at_the_profile(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The whole point: discovery hands out ids the other public reads need.

    Nothing else asserts it, and every part could be individually correct while
    the chain is broken.
    """
    await make_bookable_mentor(db_engine, "chain")

    listed = await ids(api_client)
    assert listed

    profile = await api_client.get(f"{URL}/{listed[0]}")

    assert profile.status_code == 200
    assert profile.json()["id"] == listed[0]
    assert profile.json()["session_types"], "the listed mentor must have something bookable"


async def test_a_deactivated_offering_disappears_from_every_profile(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The `is_active` filter, pinned — raised in review as unguarded.

    `service_offerings.is_active` has no application writer, exactly like
    `users.deleted_at`, and that one was pinned in identical circumstances two
    pull requests ago. The inconsistency was the reason to close this rather than
    the reasoning about whether the state can arise.

    It can: #53 makes the six rows platform-owned, and retiring one is the
    supported use of the column. Without this test the filter is a single
    unreferenced line that reads as dead code to whoever next tidies the file —
    and a retired offering silently reappears on every profile.
    """
    mentor = await make_bookable_mentor(db_engine, "retired")
    await give_offering(db_engine, mentor, "test-preparation")
    await give_offering(db_engine, mentor, "interview-preparation")

    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE service_offerings SET is_active = false WHERE slug = 'test-preparation'")
        )

    card = next(r for r in (await api_client.get(URL)).json()["data"] if r["id"] == str(mentor))
    profile = (await api_client.get(f"{URL}/{mentor}")).json()

    assert [o["slug"] for o in card["offerings"]] == ["interview-preparation"]
    assert [o["slug"] for o in profile["offerings"]] == ["interview-preparation"]


async def test_a_mentor_with_several_offerings_and_windows_appears_once(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """`EXISTS`, not joins — asserted rather than reasoned about.

    Two session types and two availability rules would multiply to four rows if
    either predicate were written as a join. On a keyset-paged list that does not
    merely repeat a card: the duplicates consume the page limit and the cursor
    advances past mentors nobody saw, so rows are lost at the boundary rather
    than shown twice.
    """
    mentor = await make_public_mentor(db_engine, "several")
    await add_session_type(db_engine, mentor, name="Quick chat", duration=15)
    await add_session_type(db_engine, mentor, name="Deep dive", duration=60)
    await add_availability(db_engine, mentor, day_of_week=1)
    await add_availability(db_engine, mentor, day_of_week=2)

    listed = await ids(api_client)

    assert listed.count(str(mentor)) == 1


async def test_each_card_carries_its_own_offerings(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Two mentors, different offerings — because one mentor cannot test a
    per-mentor grouping.

    The batched query fetches the whole page in one statement and groups by
    mentor afterwards. With a single mentor in the fixture, attributing every row
    to the first id is indistinguishable from grouping correctly, and a mutation
    doing exactly that survived. This is the same shape as the owner-scope gap
    found two pull requests ago: **a fixture holding one of something cannot test
    a filter on it.**
    """
    first = await make_bookable_mentor(db_engine, "cards-first")
    second = await make_bookable_mentor(db_engine, "cards-second")
    await give_offering(db_engine, first, "test-preparation")
    await give_offering(db_engine, second, "interview-preparation")

    body = (await api_client.get(URL)).json()
    cards = {row["id"]: [o["slug"] for o in row["offerings"]] for row in body["data"]}

    assert cards[str(first)] == ["test-preparation"]
    assert cards[str(second)] == ["interview-preparation"]


async def test_paging_follows_when_a_mentor_became_one_after_someone_else(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The order is *became a mentor*, not *signed up* — and they differ.

    Every fixture elsewhere creates the user and the mentor profile microseconds
    apart, so `users.id` and `mentor_profiles.id` sort identically and a cursor
    built from the wrong one still works. A mutation doing exactly that survived
    the paging test.

    Here three users exist first and their profiles are created in the reverse
    order — a mentee of some standing who starts mentoring after a newer signup,
    which is the case the choice of sort key was justified by. Now the two
    orderings disagree, and a cursor on the visible id skips and repeats.
    """
    async with db_engine.begin() as conn:
        users = [
            await add_user(
                conn,
                f"late-{n}@example.test",
                auth_id=uuid4(),
                first_name="Ada",
                primary_role="mentor",
                timezone="UTC",
            )
            for n in range(3)
        ]
        # The profiles are created in the **opposite** order, so `users.id` and
        # `mentor_profiles.id` disagree. Everywhere else both are inserted in one
        # breath and sort identically, which is why a cursor on the wrong column
        # went unnoticed.
        for user_id in reversed(users):
            await conn.execute(
                text(
                    "INSERT INTO mentor_profiles "
                    "(user_id, headline, approval_status, listing_status) "
                    "VALUES (:u, 'M', 'approved', 'listed')"
                ),
                {"u": user_id},
            )
    for user_id in users:
        await add_session_type(db_engine, user_id)
        await add_availability(db_engine, user_id)

    seen: list[str] = []
    url: str | None = f"{URL}?limit=1"
    for _ in range(5):
        assert url is not None
        body = (await api_client.get(url)).json()
        seen.extend(row["id"] for row in body["data"])
        if body["next_cursor"] is None:
            url = None
            break
        url = f"{URL}?limit=1&cursor={body['next_cursor']}"

    assert url is None, "paging never terminated"
    assert len(seen) == len(set(seen)), "a mentor appeared on two pages"
    assert set(seen) == {str(u) for u in users}


async def test_nobody_listed_is_an_empty_page_not_an_error(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The state a brand-new deployment is in, and the only path that reaches
    `offerings_for([])`.

    That function returns early on an empty sequence, and every other test in
    this file creates a mentor — so the guard was unreached, which is the shape
    this repository has recorded as indistinguishable from its own absence.

    An empty collection is a `200`. A `404` would say the endpoint does not
    exist, which is a different and wrong claim.
    """
    await make_public_mentor(db_engine, "not-listed", listed=False)

    response = await api_client.get(URL)

    assert response.status_code == 200
    assert response.json() == {"data": [], "next_cursor": None, "total": 0}


# --------------------------------------------------------------------------
# Search
#
# **One test per field, and that is not padding.** The document concatenates
# seven sources; omitting one does not fail, it just means nobody ever finds a
# mentor that way. There is no other signal — no error, no empty result for the
# common case, nothing a gate could see.
# --------------------------------------------------------------------------


async def set_bio(engine: AsyncEngine, mentor: UUID, about: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO user_profiles (user_id, about_me) VALUES (:u, :a)"),
            {"u": mentor, "a": about},
        )


async def set_origin_country(engine: AsyncEngine, mentor: UUID, code: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO user_profiles (user_id, origin_country_id) "
                "VALUES (:u, (SELECT id FROM countries WHERE code = :c))"
            ),
            {"u": mentor, "c": code},
        )


async def set_study(
    engine: AsyncEngine, mentor: UUID, *, code: str = "", program: str = ""
) -> None:
    async with engine.begin() as conn:
        if code:
            await conn.execute(
                text(
                    "UPDATE mentor_profiles SET primary_study_country_id = "
                    "(SELECT id FROM countries WHERE code = :c) WHERE user_id = :u"
                ),
                {"u": mentor, "c": code},
            )
        if program:
            await conn.execute(
                text("UPDATE mentor_profiles SET primary_study_program = :p WHERE user_id = :u"),
                {"u": mentor, "p": program},
            )


async def test_search_finds_a_mentor_by_first_name(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor = await make_bookable_mentor(db_engine, "q-first")

    assert str(mentor) in await ids(api_client, f"{URL}?q=Ada")


async def test_search_finds_a_mentor_by_last_name(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor = await make_bookable_mentor(db_engine, "q-last")

    assert str(mentor) in await ids(api_client, f"{URL}?q=Lovelace")


async def test_search_finds_a_mentor_by_headline(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor = await make_bookable_mentor(db_engine, "q-headline")
    await set_headline(db_engine, mentor, "Astrophysics admissions")

    assert str(mentor) in await ids(api_client, f"{URL}?q=astrophysics")


async def test_search_finds_a_mentor_by_primary_study_program(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor = await make_bookable_mentor(db_engine, "q-program")
    await set_study(db_engine, mentor, program="Naval Architecture")

    assert str(mentor) in await ids(api_client, f"{URL}?q=naval")


async def test_search_finds_a_mentor_by_school(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Through `education_entries`, which is one-to-many — the field that forces
    the document to exist rather than being a plain column comparison."""
    mentor = await make_bookable_mentor(db_engine, "q-school")
    await add_education(db_engine, mentor, school="Obafemi Awolowo University")

    assert str(mentor) in await ids(api_client, f"{URL}?q=Awolowo")


async def test_search_finds_a_mentor_by_the_course_the_card_shows(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The subject printed on the card must be the subject that finds it.

    `study_course` holds what a mentee means by a subject — `Mathematics`,
    `Physics` — and is populated on 21 of 21 dev-export rows. `study_program`
    holds degree *names* like `BSc (Bachelor of Science)` on 8. The document
    indexed only the latter, so searching the word displayed on every card
    returned nothing, and no test noticed because each of them searched by name,
    school or country instead.

    Found while adding `study_course` to the card, from the same field confusion:
    the two columns look interchangeable and are not.
    """
    mentor = await make_bookable_mentor(db_engine, "q-course")
    await add_education(db_engine, mentor, course="Astrophysics")

    assert str(mentor) in await ids(api_client, f"{URL}?q=Astrophysics")


async def test_search_still_finds_a_mentor_by_the_degree_name(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """`study_program` is **added to**, not replaced by, `study_course`.

    "Bachelor of Science" is a plausible query, and 8 export rows carry one.
    Dropping the field to fix the other would trade one silent miss for another.
    """
    mentor = await make_bookable_mentor(db_engine, "q-program")
    await add_education(db_engine, mentor, course=None, program="BEng (Bachelor of Engineering)")

    assert str(mentor) in await ids(api_client, f"{URL}?q=Engineering")


async def test_search_finds_a_mentor_by_study_country(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor = await make_bookable_mentor(db_engine, "q-study-country")
    await set_study(db_engine, mentor, code="GB")

    assert str(mentor) in await ids(api_client, f"{URL}?q=United Kingdom")


async def test_search_finds_a_mentor_by_origin_country(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor = await make_bookable_mentor(db_engine, "q-origin")
    await set_origin_country(db_engine, mentor, "NG")

    assert str(mentor) in await ids(api_client, f"{URL}?q=Nigeria")


async def test_search_finds_a_mentor_by_bio(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The seventh field, and the one the schema anticipated: M2 built
    `ix_user_profiles_about_fts` for a bio search that never shipped."""
    mentor = await make_bookable_mentor(db_engine, "q-bio")
    await set_bio(db_engine, mentor, "I coach on scholarship essays.")

    assert str(mentor) in await ids(api_client, f"{URL}?q=scholarship")


# --------------------------------------------------------------------------
# What the configuration split buys, in both directions
# --------------------------------------------------------------------------


async def test_a_name_is_not_stemmed(api_client: httpx.AsyncClient, db_engine: AsyncEngine) -> None:
    """`simple` on the name fields, pinned by the reason for choosing it.

    `english` reduces "Harding" to the lexeme `hard`, so a search for **hard**
    would *exactly* match a mentor with that surname. Four of the seven fields
    are proper nouns, which is why they are not stemmed.

    Since #227 "hard" does find Harding — as a prefix, the second tier — so the
    guarantee is now ranking: somebody who actually wrote "hard" outranks the
    surname that merely starts with it. Stemming the name would make both exact
    and could put Harding first.
    """
    # Created first, so it can only lead by tier: ties break on id descending.
    exact = await make_bookable_mentor(db_engine, "q-hard-exact")
    await set_headline(db_engine, exact, "Hard work pays")
    harding = await make_bookable_mentor(db_engine, "q-harding")
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE users SET last_name = 'Harding' WHERE id = :u"), {"u": harding}
        )

    assert str(harding) in await ids(api_client, f"{URL}?q=Harding")
    found = await ids(api_client, f"{URL}?q=hard")
    assert found.index(str(exact)) < found.index(str(harding))


async def test_prose_is_stemmed(api_client: httpx.AsyncClient, db_engine: AsyncEngine) -> None:
    """The other half: `english` on the prose fields.

    Without it "studying" and "study" are different tokens and a mentee typing
    one misses the other. Both halves need pinning or the split is only half
    guarded — a single config would pass one of these two tests.
    """
    mentor = await make_bookable_mentor(db_engine, "q-stem")
    await set_bio(db_engine, mentor, "I enjoy studying admissions essays.")

    assert str(mentor) in await ids(api_client, f"{URL}?q=study")


async def test_a_name_match_outranks_a_country_match(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Weights, asserted by the ordering they exist to produce.

    Without `setweight` a country match scores identically to a name match, and
    somebody searching a surname gets everyone who studied in a country of that
    name first.
    """
    # **The name match is created first, deliberately.** Ties break on
    # `mentor_profiles.id DESC`, so creating it second would let it win on the
    # tiebreak whether or not weights exist — and a mutation stripping
    # `setweight` survived on exactly that. Created first, it can only come out
    # on top if it genuinely outranks.
    by_name = await make_bookable_mentor(db_engine, "q-rank-name")
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE users SET last_name = 'Nigeria' WHERE id = :u"), {"u": by_name}
        )
    by_country = await make_bookable_mentor(db_engine, "q-rank-country")
    await set_study(db_engine, by_country, code="NG")

    found = await ids(api_client, f"{URL}?q=Nigeria")

    assert found.index(str(by_name)) < found.index(str(by_country))


# --------------------------------------------------------------------------
# What search must not do
# --------------------------------------------------------------------------


async def test_deleted_education_does_not_make_a_mentor_findable(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The sixth soft delete of this milestone, and the only one in a subquery."""
    mentor = await make_bookable_mentor(db_engine, "q-deleted-school")
    await add_education(db_engine, mentor, school="Deleted Polytechnic", deleted=True)

    assert str(mentor) not in await ids(api_client, f"{URL}?q=Polytechnic")


@pytest.mark.parametrize(
    ("reason", "knob"),
    [("unlisted", {"listed": False}), ("unapproved", {"approved": False})],
)
async def test_search_applies_the_same_visibility_as_browse(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, reason: str, knob: dict
) -> None:
    """A search path that forgot the predicates would be a leak with a text box
    in front of it."""
    mentor = await make_bookable_mentor(db_engine, f"q-hidden-{reason}", **knob)

    assert str(mentor) not in await ids(api_client, f"{URL}?q=Ada")


async def test_search_applies_the_same_visibility_rule_as_browse(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor = await make_public_mentor(db_engine, "q-unbookable")
    await add_availability(db_engine, mentor)  # hours, but nothing to book

    assert (await card(api_client, mentor, f"{URL}?q=Ada"))["taking_bookings"] is False


async def test_a_blank_q_browses_rather_than_searching(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """An empty box is the resting state of a search field. Answering it with
    nothing would make the page look broken before anybody typed."""
    mentor = await make_bookable_mentor(db_engine, "q-blank")

    for url in (URL, f"{URL}?q=", f"{URL}?q=%20%20"):
        assert str(mentor) in await ids(api_client, url), url


async def test_a_q_that_parses_to_nothing_returns_nothing(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Different from blank, and the distinction matters.

    `websearch_to_tsquery` yields an empty query for input that is all stop words
    or punctuation. That legitimately matches nobody — but treating it as *blank*
    would return the entire directory to somebody who searched for "the".
    """
    await make_bookable_mentor(db_engine, "q-stopword")

    assert await ids(api_client, f"{URL}?q=the") == []


async def test_search_paging_returns_each_mentor_once(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    expected = {str(await make_bookable_mentor(db_engine, f"q-page-{n}")) for n in range(3)}

    seen: list[str] = []
    url: str | None = f"{URL}?q=Lovelace&limit=1"
    for _ in range(5):
        assert url is not None
        body = (await api_client.get(url)).json()
        seen.extend(row["id"] for row in body["data"])
        if body["next_cursor"] is None:
            url = None
            break
        url = f"{URL}?q=Lovelace&limit=1&cursor={body['next_cursor']}"

    assert url is None, "paging never terminated"
    assert len(seen) == len(set(seen)), "a mentor appeared on two pages"
    assert set(seen) == expected


async def test_a_browse_cursor_is_refused_by_a_search(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The two tokens look identical and mean different things.

    Untagged, a browse cursor replayed against a search would decode to a
    plausible offset and return a confidently wrong page — the worst kind of bug,
    because it looks like bad relevance rather than a mistake.
    """
    for _ in range(2):
        await make_bookable_mentor(db_engine, f"q-mix-{_}")

    browse = (await api_client.get(f"{URL}?limit=1")).json()["next_cursor"]
    assert browse

    response = await api_client.get(f"{URL}?q=Lovelace&limit=1&cursor={browse}")

    assert response.status_code == 422


async def test_a_search_cursor_is_refused_by_a_browse(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    for _ in range(2):
        await make_bookable_mentor(db_engine, f"q-mix-back-{_}")

    search = (await api_client.get(f"{URL}?q=Lovelace&limit=1")).json()["next_cursor"]
    assert search

    response = await api_client.get(f"{URL}?limit=1&cursor={search}")

    assert response.status_code == 422


async def test_a_search_cannot_be_paged_past_the_depth_cap(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Elasticsearch refuses past 10,000 by default and Google stops near 1,000:
    capping is what the category does, not a limitation this build invented."""
    await make_bookable_mentor(db_engine, "q-deep")
    from app.api.schemas.common import encode_offset_cursor

    too_deep = encode_offset_cursor(MAX_SEARCH_OFFSET + 1)

    response = await api_client.get(f"{URL}?q=Lovelace&cursor={too_deep}")

    assert response.status_code == 422


async def test_the_last_page_of_a_search_ends_rather_than_offering_a_dead_cursor(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Follow `next_cursor` to the end and it must run out, not 422.

    The endpoint refused a token past the cap from the first commit, and minted
    one anyway on the last page — so a client that did exactly what the envelope
    told it to ended a deep search on an error. The refusal was tested and the
    minting was not, which is why nothing caught it: `next_cursor` was only ever
    *read*, never *followed*.

    The cap is lowered rather than seeding 501 mentors. What is under test is the
    arithmetic between what the endpoint issues and what it accepts, and that is
    the same at 4 as at 500.
    """
    monkeypatch.setattr(common, "MAX_SEARCH_OFFSET", 4)
    for i in range(9):
        await make_bookable_mentor(db_engine, f"walk{i}")

    cursor, hops = None, 0
    while hops < 10:
        query = f"{URL}?q=Lovelace&limit=2" + (f"&cursor={cursor}" if cursor else "")
        response = await api_client.get(query)
        assert response.status_code == 200, f"hop {hops}: {response.text}"
        cursor = response.json()["next_cursor"]
        hops += 1
        if cursor is None:
            break

    assert cursor is None, "followed ten cursors and the endpoint still offered another"


async def test_the_cursor_at_exactly_the_cap_is_still_a_real_page(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`<=`, not `<`. The off-by-one drops the last page and looks like the fix."""
    monkeypatch.setattr(common, "MAX_SEARCH_OFFSET", 4)
    for i in range(7):
        await make_bookable_mentor(db_engine, f"edge{i}")

    at_cap = common.next_offset_cursor(4)

    assert at_cap is not None, "the cap itself is a page, not past the end"
    response = await api_client.get(f"{URL}?q=Lovelace&limit=2&cursor={at_cap}")
    assert response.status_code == 200, response.text
    assert response.json()["data"], "offset 4 of 7 matches must return rows"


async def test_a_fabricated_negative_offset_is_refused(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """`int("-1")` parses, so only the range check stops it.

    Found while planning the mutation batch rather than while writing the guard:
    the cap's lower bound had no test, and the upper bound's tests would not have
    noticed it going. Postgres refuses a negative `OFFSET` outright, so without
    this the fabricated token is a 500 rather than a wrong page.
    """
    await make_bookable_mentor(db_engine, "q-negative")
    backwards = base64.urlsafe_b64encode(b"-1").decode()

    response = await api_client.get(f"{URL}?q=Lovelace&cursor={backwards}")

    assert response.status_code == 422


# --------------------------------------------------------------------------
# Filtering by offering
#
# **Any of the slugs, and with `q`.** Chips in one category widen: a mentee who
# picks two kinds of help wants mentors for either. The several-slug test holds a
# mentor with both, one with each, and one with neither, because an AND passes
# any test where nobody holds only part of the set, and reading one slug passes
# any test where only the first is held.
# --------------------------------------------------------------------------


async def test_one_offering_lists_only_the_mentors_who_give_it(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    giver = await make_bookable_mentor(db_engine, "filter-giver")
    other = await make_bookable_mentor(db_engine, "filter-other")
    await give_offering(db_engine, giver, "test-preparation")
    await give_offering(db_engine, other, "interview-preparation")

    assert await ids(api_client, f"{URL}?offering=test-preparation") == [str(giver)]


async def test_several_offerings_list_mentors_who_give_any_of_them_once(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    both = await make_bookable_mentor(db_engine, "filter-both")
    first = await make_bookable_mentor(db_engine, "filter-first")
    second = await make_bookable_mentor(db_engine, "filter-second")
    neither = await make_bookable_mentor(db_engine, "filter-neither")
    for slug in ("test-preparation", "interview-preparation"):
        await give_offering(db_engine, both, slug)
    await give_offering(db_engine, first, "test-preparation")
    await give_offering(db_engine, second, "interview-preparation")
    await give_offering(db_engine, neither, "scholarships-financial-aid")

    url = f"{URL}?offering=test-preparation&offering=interview-preparation"
    listed = await ids(api_client, url)

    assert sorted(listed) == sorted([str(both), str(first), str(second)])
    assert len(listed) == len(set(listed)), "a mentor holding both appeared twice"


async def test_the_offering_filter_narrows_a_search_too(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Search reads the same `_who()` scope, so it must read the filter too —
    the half with a text box in front of it is the worse one to forget."""
    giver = await make_bookable_mentor(db_engine, "filter-search-giver")
    other = await make_bookable_mentor(db_engine, "filter-search-other")
    await give_offering(db_engine, giver, "test-preparation")

    assert set(await ids(api_client, f"{URL}?q=Ada")) == {str(giver), str(other)}
    assert await ids(api_client, f"{URL}?q=Ada&offering=test-preparation") == [str(giver)]


async def test_filtered_paging_walks_only_the_mentors_who_match(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    matching = set()
    for n in range(3):
        mentor = await make_bookable_mentor(db_engine, f"filter-page-{n}")
        if n != 1:
            await give_offering(db_engine, mentor, "test-preparation")
            matching.add(str(mentor))

    seen: list[str] = []
    query = "offering=test-preparation&limit=1"
    url: str | None = f"{URL}?{query}"
    for _ in range(5):  # bounded: a cursor that never advances fails rather than hangs
        assert url is not None
        body = (await api_client.get(url)).json()
        seen.extend(row["id"] for row in body["data"])
        if body["next_cursor"] is None:
            url = None
            break
        url = f"{URL}?{query}&cursor={body['next_cursor']}"

    assert url is None, "paging never terminated"
    assert sorted(seen) == sorted(matching)


async def test_an_offering_nobody_gives_is_an_empty_page(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """A real slug that matches nobody is `200` and empty — the empty state the
    design draws. Only a slug that is not a slug is the client's mistake."""
    await make_bookable_mentor(db_engine, "filter-none")

    assert await ids(api_client, f"{URL}?offering=test-preparation") == []


@pytest.mark.parametrize("slug", ["no-such-offering", "Test-Preparation"])
async def test_an_unknown_offering_is_a_client_error(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, slug: str
) -> None:
    """Refused rather than matching nobody: a typo'd chip would otherwise show
    "no mentors" and look like a supply problem. Relaxing a `422` later breaks no
    client; tightening an empty page into one would."""
    await make_bookable_mentor(db_engine, "filter-unknown")

    response = await api_client.get(f"{URL}?offering=test-preparation&offering={slug}")

    assert response.status_code == 422
    assert slug in response.text


async def test_a_retired_offering_is_refused_like_an_unknown_one(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Retired offerings are already hidden from every card and profile. A
    filter that still matched on one would list a mentor for a reason their card
    cannot show."""
    mentor = await make_bookable_mentor(db_engine, "filter-retired")
    await give_offering(db_engine, mentor, "test-preparation")
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE service_offerings SET is_active = false WHERE slug = 'test-preparation'")
        )

    response = await api_client.get(f"{URL}?offering=test-preparation")

    assert response.status_code == 422


@pytest.mark.parametrize("value", ["", "%00", "%20"])
async def test_an_empty_offering_browses_rather_than_filtering(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, value: str
) -> None:
    """The same rule `?q=` follows: an empty value is no filter, not a slug
    called nothing."""
    mentor = await make_bookable_mentor(db_engine, "filter-empty")

    assert await ids(api_client, f"{URL}?offering={value}") == [str(mentor)]


async def test_the_offering_count_is_bounded(api_client: httpx.AsyncClient) -> None:
    """Counted before de-duplication, so repeats of one real slug hit it too."""
    ten = "&".join(["offering=test-preparation"] * 10)

    assert (await api_client.get(f"{URL}?{ten}")).status_code == 200
    assert (await api_client.get(f"{URL}?{ten}&offering=test-preparation")).status_code == 422


async def test_an_overlong_offering_is_refused_before_it_is_echoed(
    api_client: httpx.AsyncClient,
) -> None:
    response = await api_client.get(f"{URL}?offering={'x' * 61}")

    assert response.status_code == 422
    assert "x" * 61 not in response.text


async def test_every_catalogue_offering_is_one_the_filter_accepts(
    api_client: httpx.AsyncClient,
) -> None:
    """The catalogue is where clients read slugs from and the filter is what
    refuses them, and each decides "live" through its own query. This fails the
    day the two disagree, which is the only form of the rule a gate can see."""
    catalogue = await api_client.get("/api/v1/catalog/service-offerings")
    slugs = [row["code"] for row in catalogue.json()["data"]]
    assert slugs, "the catalogue lists offerings at all"

    for slug in slugs:
        response = await api_client.get(URL, params={"offering": slug})
        assert response.status_code == 200, (slug, response.text)


# --------------------------------------------------------------------------
# Total
#
# **Walked, not reasoned about.** `total` claims to describe the pages; the only
# honest test is to page through all of them and count what came back. A count
# that read a different scope — missing the bookable rule, the filter or the
# text match — would still return a plausible number.
# --------------------------------------------------------------------------


async def test_the_total_is_how_many_mentors_the_pages_list(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    for n in range(3):
        await make_bookable_mentor(db_engine, f"total-{n}")
    await make_public_mentor(db_engine, "total-not-bookable")  # listed: counted (#219)
    await make_public_mentor(db_engine, "total-unlisted", listed=False)

    total, seen = await walk(api_client, "")

    assert total == len(seen) == 4


async def test_the_total_counts_only_what_the_offering_filter_lists(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    for n in range(3):
        mentor = await make_bookable_mentor(db_engine, f"total-filter-{n}")
        if n:
            await give_offering(db_engine, mentor, "test-preparation")

    total, seen = await walk(api_client, "offering=test-preparation")

    assert total == len(seen) == 2


async def test_the_total_counts_only_what_a_search_matches(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    for n in range(3):
        mentor = await make_bookable_mentor(db_engine, f"total-search-{n}")
        if n:
            await set_headline(db_engine, mentor, "Chemistry tutor")

    total, seen = await walk(api_client, "q=chemistry")

    assert total == len(seen) == 2


async def test_no_mentors_is_a_total_of_zero(api_client: httpx.AsyncClient) -> None:
    """Zero is a real answer; null is reserved for "not counted on this page"."""
    body = (await api_client.get(URL)).json()

    assert body["total"] == 0
