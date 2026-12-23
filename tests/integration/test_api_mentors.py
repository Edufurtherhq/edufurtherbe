"""The public mentor profile — the third read with no viewer, and the first
reachable by two different handles.

**Every refusal is tested by id *and* by slug.** A second lookup path is where a
visibility clause goes missing, and that is not a hypothetical here: every bug
found in this milestone's public endpoints has been a predicate present on one
path and absent from another. The parametrisation is the point.
"""

from __future__ import annotations

from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import (
    add_availability,
    add_session_type,
    make_bookable_mentor,
    make_public_mentor,
)
from tests.integration.helpers.api_mentor_search import give_offering
from tests.integration.helpers.api_mentors import set_study_country

from conftest import add_user, legacy_id

pytestmark = [pytest.mark.db, pytest.mark.anyio]


def url(handle: object) -> str:
    return f"/api/v1/mentors/{handle}"


async def give_profile(
    engine: AsyncEngine,
    user_id: UUID,
    *,
    about: str = "I help with SOPs.",
    avatar: str | None = "https://cdn.test/a.png",
) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO user_profiles (user_id, about_me, avatar_url, social_linkedin) "
                "VALUES (:u, :b, :a, 'https://linkedin.test/ada')"
            ),
            {"u": user_id, "b": about, "a": avatar},
        )


#: Every way `/mentors/{handle}` resolves a mentor: the id, the slug, and the
#: two legacy app ids old profile links carry.
HANDLES = ["id", "slug", "user-legacy", "mentor-legacy"]


async def handle_for(engine: AsyncEngine, mentor: UUID, slug: str, by: str) -> str:
    """The handle `by` names for ``mentor``, storing a legacy id if needed."""
    if by == "id":
        return str(mentor)
    if by == "slug":
        return slug
    legacy = legacy_id()
    statement = {
        "user-legacy": "UPDATE users SET legacy_bubble_id = :l WHERE id = :u",
        "mentor-legacy": "UPDATE mentor_profiles SET legacy_bubble_id = :l WHERE user_id = :u",
    }[by]
    async with engine.begin() as conn:
        await conn.execute(text(statement), {"u": mentor, "l": legacy})
    return legacy


# --------------------------------------------------------------------------
# Reachable, by any handle
# --------------------------------------------------------------------------


@pytest.mark.parametrize("by", ["user-legacy", "mentor-legacy"])
async def test_a_legacy_profile_link_reaches_the_same_mentor(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, by: str
) -> None:
    """Old profile links carry the legacy User id or the legacy mentor
    record's id; either reads the profile, whose slug the client redirects to.
    The legacy id is accepted, never echoed."""
    slug = f"ada-{by}"
    mentor = await make_bookable_mentor(db_engine, by, slug=slug)
    legacy = await handle_for(db_engine, mentor, slug, by)

    response = await api_client.get(url(legacy))

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == str(mentor)
    assert body["slug"] == slug
    assert legacy not in response.text


async def test_an_unknown_legacy_id_is_a_404(api_client: httpx.AsyncClient) -> None:
    assert (await api_client.get(url("1726837410805x205680694778626500"))).status_code == 404


async def test_a_legacy_id_of_a_member_who_is_not_a_mentor_is_a_404(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """A member has no public page, and the 404 never says they exist."""
    async with db_engine.begin() as conn:
        member = await add_user(conn, "legacy-member@example.test")
    legacy = await handle_for(db_engine, member, "", "user-legacy")

    assert (await api_client.get(url(legacy))).status_code == 404


async def test_a_mentor_is_readable_by_id_without_a_token(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor = await make_bookable_mentor(db_engine, "by-id", slug="ada-by-id")
    await give_profile(db_engine, mentor)

    response = await api_client.get(url(mentor))

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == str(mentor)
    assert body["first_name"] == "Ada"
    assert body["headline"] == "M"
    assert body["about_me"] == "I help with SOPs."


async def test_the_same_mentor_is_readable_by_slug(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The legacy profile link keeps working — decision #28's whole reason."""
    mentor = await make_bookable_mentor(db_engine, "by-slug", slug="ada-by-slug")
    await give_profile(db_engine, mentor)

    body = (await api_client.get(url("ada-by-slug"))).json()

    assert body["id"] == str(mentor)
    assert body["slug"] == "ada-by-slug"


async def test_a_mentor_is_reachable_by_id_and_always_has_a_slug(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Every account has a handle (#684), a placeholder at least, so `slug`
    is a required string; the id still addresses the profile."""
    mentor = await make_bookable_mentor(db_engine, "no-slug")

    body = (await api_client.get(url(mentor))).json()

    assert body["slug"].startswith("user-")  # the placeholder every account starts with
    assert body["id"] == str(mentor)


async def test_a_mentor_with_no_user_profile_row_still_renders(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The join is outer. A mentor who never wrote a bio has no `user_profiles`
    row at all, and an inner join would 404 them — indistinguishable from "not
    listed", and debugged in the authorization code where the defect is not."""
    mentor = await make_bookable_mentor(db_engine, "no-user-profile", slug="bare")

    response = await api_client.get(url(mentor))

    assert response.status_code == 200
    assert response.json()["about_me"] is None
    assert response.json()["avatar_url"] is None


# --------------------------------------------------------------------------
# Refusals — every reason, on both handles
# --------------------------------------------------------------------------


@pytest.mark.parametrize("by", HANDLES)
@pytest.mark.parametrize(
    ("reason", "knob"),
    [("unlisted", {"listed": False}), ("unapproved", {"approved": False})],
)
async def test_a_mentor_who_is_not_public_is_a_404(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, by: str, reason: str, knob: dict
) -> None:
    slug = f"{reason}-{by}"
    mentor = await make_public_mentor(db_engine, slug, slug=slug, **knob)

    response = await api_client.get(url(await handle_for(db_engine, mentor, slug, by)))

    assert response.status_code == 404


@pytest.mark.parametrize("by", HANDLES)
@pytest.mark.parametrize("table", ["mentor_profiles", "users"])
async def test_a_soft_deleted_mentor_is_a_404(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, by: str, table: str
) -> None:
    """**Two soft deletes on two tables**, each with its own `deleted_at` and
    nothing tying them. Both shipped as bugs on the other public endpoints, one
    sweep apart, so both are asserted here on both handles."""
    # `ck_users_slug_is_url_safe` is `^[a-z0-9-]+$` — no underscores, which
    # the table name carries. The same CHECK is why a UUID string is a legal
    # slug, and why the handle is parsed rather than pattern-matched.
    slug = f"deleted-{table.replace('_', '-')}-{by}"
    mentor = await make_public_mentor(db_engine, slug, slug=slug)
    statement = {
        "mentor_profiles": "UPDATE mentor_profiles SET deleted_at = now() WHERE user_id = :u",
        "users": "UPDATE users SET deleted_at = now() WHERE id = :u",
    }[table]
    handle = await handle_for(db_engine, mentor, slug, by)
    async with db_engine.begin() as conn:
        await conn.execute(text(statement), {"u": mentor})

    response = await api_client.get(url(handle))

    assert response.status_code == 404


async def test_a_user_who_is_not_a_mentor_is_a_404(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    async with db_engine.begin() as conn:
        mentee = await add_user(
            conn,
            "plain@example.test",
            auth_id=uuid4(),
            first_name="Bo",
            primary_role="mentee",
            timezone="UTC",
        )

    assert (await api_client.get(url(mentee))).status_code == 404


@pytest.mark.parametrize("handle", ["nobody-at-all", "019ff5c8-bb86-7f52-b01f-026ad188b66e"])
async def test_an_unknown_handle_is_a_404(api_client: httpx.AsyncClient, handle: str) -> None:
    """A slug that matches nobody and a well-formed id that matches nobody get
    the same answer — the id is not rejected differently for being parseable."""
    assert (await api_client.get(url(handle))).status_code == 404


# --------------------------------------------------------------------------
# What the response carries
# --------------------------------------------------------------------------


async def test_the_inlined_session_types_match_the_standalone_endpoint(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """One function, two doors. Asserted against each other rather than against
    a hand-written expectation, so the two cannot drift apart later."""
    mentor = await make_public_mentor(db_engine, "inline", slug="inline")
    await add_session_type(db_engine, mentor, name="Deep dive", duration=60)
    await add_session_type(db_engine, mentor, name="Quick chat", duration=15)
    # Hours, so the profile is live (#15) without adding a third offering.
    await add_availability(db_engine, mentor)

    inlined = (await api_client.get(url(mentor))).json()["session_types"]
    standalone = (await api_client.get(f"/api/v1/users/{mentor}/session-types")).json()["data"]

    assert inlined == standalone
    assert [t["name"] for t in inlined] == ["Deep dive", "Quick chat"]


async def test_offerings_are_the_taxonomy_in_platform_order(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """`sort_order`, not alphabetical: the platform decides how these read."""
    mentor = await make_bookable_mentor(db_engine, "offerings", slug="offerings")
    await give_offering(db_engine, mentor, "interview-preparation")  # sort_order 60
    await give_offering(db_engine, mentor, "test-preparation")  # sort_order 10

    body = (await api_client.get(url(mentor))).json()

    assert [o["slug"] for o in body["offerings"]] == [
        "test-preparation",
        "interview-preparation",
    ]


async def test_offerings_are_scoped_to_the_mentor_asked_for(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """A second mentor, so `mentor_user_id` can fail.

    With one mentor in the database the scope predicate is unfalsifiable — every
    row belongs to them, so dropping it returns the same list. This is the shape
    non-negotiable #5 names: object-level authorization scoped in the query, and
    a scope nothing can fail is not pinned.
    """
    asked_for = await make_bookable_mentor(db_engine, "scoped-a", slug="scoped-a")
    somebody_else = await make_bookable_mentor(db_engine, "scoped-b", slug="scoped-b")
    await give_offering(db_engine, asked_for, "test-preparation")
    await give_offering(db_engine, somebody_else, "interview-preparation")

    body = (await api_client.get(url(asked_for))).json()

    assert [o["slug"] for o in body["offerings"]] == ["test-preparation"]


async def test_countries_come_as_names_and_as_catalogue_ids(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The name to show, and the `/catalog/countries` id to prefill a picker
    with: names are not unique, and the profile writes take ids. An id alone
    was once refused as unusable; the catalogue now publishes it."""
    mentor = await make_bookable_mentor(db_engine, "country", slug="country")
    await set_study_country(db_engine, mentor, "GB")
    async with db_engine.connect() as conn:
        gb = (await conn.execute(text("SELECT id FROM countries WHERE code = 'GB'"))).scalar_one()

    body = (await api_client.get(url(mentor))).json()

    assert body["primary_study_country"] == "United Kingdom"
    assert body["primary_study_country_id"] == str(gb)
    assert body["origin_country"] is None
    assert body["origin_country_id"] is None


async def test_no_private_field_reaches_the_public_profile(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The allowlist, asserted rather than assumed.

    **`custom_meeting_url` was the sharpest case and is gone.** A static room
    link is a bearer credential anyone holding it can walk into, and this test
    proved one never reached the public profile — until D88's contract step
    removed the column, at which point the assertion could no longer fail. The
    email and status assertions below are the live half.

    If booking reintroduces a URL for the custom venue, the assertion comes back
    with it. That is the condition, written down rather than left to whoever
    notices.
    """
    # Bookable, so the profile is a 200 (#192): a 404 body would pass this test
    # whatever the profile leaked.
    mentor = await make_bookable_mentor(db_engine, "private", slug="private")
    await give_profile(db_engine, mentor)

    response = await api_client.get(url(mentor))
    raw = response.text

    assert response.status_code == 200
    assert "mentor-private@example.test" not in raw
    assert "email" not in raw
    assert "approval_status" not in raw
    assert "listing_status" not in raw
    assert "gender" not in raw
