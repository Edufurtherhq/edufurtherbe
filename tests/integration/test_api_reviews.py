"""Writing a review, correcting it, and being told why not.

Three rules meet on this surface and each can refuse a request that is perfectly
well formed:

    one review per session          terminal — the answer never changes
    one per offering per interval   temporary — it changes when the window passes
    ten minutes to correct          temporary in the other direction

**The two `409`s carry problem types, and that is what these tests pin.** A
client that cannot tell "never" from "not yet" either retries forever or
abandons a review it could have written next month, and the message text is not
something a client may branch on. Settled decision #110 shipped a `409` without
a type and named this exact condition as the trigger for adding one.

Sessions are inserted `completed` rather than driven through the lifecycle,
following `factories.add_completed_sessions`: the state is producible and the
route under test reads `status`, so booking and settling each one would add a
minute of runtime and no coverage.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from tests.integration.factories import (
    make_public_mentor,
    token_for,
    until_blocked,
)
from tests.integration.helpers.api_reviews import (
    BODY,
    World,
    world,  # noqa: F401 - fixtures
)

from app.api.schemas.common import MAX_PAGE_SIZE
from app.core.config import Settings
from app.core.errors import AlreadyReviewedError, NotFoundError
from app.domain.reviews import REVIEW_INTERVAL, edit_window
from app.infra.db.review_writer import edit_review, write_review
from app.infra.storage.supabase import SupabaseStorage
from conftest import add_user, api_token, bearer, build_api_app

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

#: The window a deployment with nothing configured gets.
REVIEW_EDIT_WINDOW = edit_window(Settings(_env_file=None))

ALREADY = "/problems/review-already-exists"
TOO_SOON = "/problems/review-interval-not-elapsed"


# --------------------------------------------------------------------------
# Writing one
# --------------------------------------------------------------------------


async def test_a_mentee_reviews_a_completed_session(world: World) -> None:  # noqa: F811
    session_id = await world.completed(world.offering_a)

    response = await world.review(session_id)

    assert response.status_code == 201
    assert response.json()["session_id"] == session_id
    # The header points at the thing just made, like every other creating route.
    assert response.headers["Location"] == f"/api/v1/reviews/{response.json()['id']}"


async def test_the_answers_come_back_as_words(world: World) -> None:  # noqa: F811
    """The column stores `3`; the contract says `great`.

    A magic number on the wire is a value whose meaning lives in a document,
    which is the half of settled decision #100 that still applies once the
    column has been argued out of `text`.
    """
    session_id = await world.completed(world.offering_a)

    body = (await world.review(session_id)).json()

    assert body["communication_rating"] == "great"
    assert body["knowledge_rating"] == "okay"


async def test_the_mentor_is_taken_from_the_session_not_the_request(world: World) -> None:  # noqa: F811
    """The invariant no `CHECK` can express, enforced where it can be.

    `reviewed_for` must equal `sessions.mentor_id`, and a constraint cannot span
    two tables. Sending a different mentor must not move it — the field is not
    part of the contract at all, so it is ignored rather than honoured.
    """
    session_id = await world.completed(world.offering_a)
    stranger = await make_public_mentor(world.engine, uuid4().hex[:8])

    body = (await world.review(session_id, reviewed_for=str(stranger))).json()

    assert body["reviewed_for"] == str(world.mentor)


async def test_the_platform_feedback_is_never_published(world: World) -> None:  # noqa: F811
    """`private_review` is accepted, stored, and absent from every read model but
    the author's own `GET` (and moderation's)."""
    session_id = await world.completed(world.offering_a)

    body = (
        await world.review(session_id, private_review="The join button was hard to find")
    ).json()

    assert "private_review" not in body


# --------------------------------------------------------------------------
# Who may write, and about what
# --------------------------------------------------------------------------


async def test_somebody_elses_session_is_not_found(world: World) -> None:  # noqa: F811
    """`404`, not `403`: a `403` confirms the id names a real session."""
    async with world.engine.begin() as conn:
        other = await add_user(
            conn,
            f"other-{uuid4().hex[:8]}@example.test",
            first_name="Other",
            primary_role="mentee",
            timezone="Africa/Lagos",
        )
        session_id = str(
            (
                await conn.execute(
                    text(
                        "INSERT INTO sessions (mentor_id, mentee_id, session_type_id, "
                        "starts_at, duration_minutes, status) "
                        "VALUES (:m, :e, :t, now() - interval '2 days', 45, 'completed') "
                        "RETURNING id"
                    ),
                    {"m": world.mentor, "e": other, "t": world.offering_a},
                )
            ).scalar_one()
        )

    assert (await world.review(session_id)).status_code == 404


async def test_a_session_that_has_not_completed_cannot_be_reviewed(world: World) -> None:  # noqa: F811
    """Same `404`. A session still to happen is not a thing there is an opinion
    about, and separating it from *not yours* would leak which ids are real."""
    session_id = await world.completed(world.offering_a)
    async with world.engine.begin() as conn:
        await conn.execute(
            text("UPDATE sessions SET status = 'confirmed' WHERE id = :i"), {"i": session_id}
        )

    assert (await world.review(session_id)).status_code == 404


async def test_an_unknown_session_is_not_found(world: World) -> None:  # noqa: F811
    assert (await world.review(str(uuid4()))).status_code == 404


# --------------------------------------------------------------------------
# The two refusals, and the types that tell them apart
# --------------------------------------------------------------------------


async def test_reviewing_the_same_session_twice_is_terminal(world: World) -> None:  # noqa: F811
    session_id = await world.completed(world.offering_a)
    await world.review(session_id)

    response = await world.review(session_id)

    assert response.status_code == 409
    assert response.json()["type"] == ALREADY


async def test_a_second_session_on_the_same_offering_waits(world: World) -> None:  # noqa: F811
    """The interval, and the type that says it will pass."""
    await world.review(await world.completed(world.offering_a, days_ago=1))

    response = await world.review(await world.completed(world.offering_a, days_ago=2))

    assert response.status_code == 409
    assert response.json()["type"] == TOO_SOON


async def test_a_different_offering_may_be_reviewed_straight_away(world: World) -> None:  # noqa: F811
    """**The reason the interval is per offering rather than per mentor.**

    A mentor strong at CV review and weak at interview prep is two facts. A
    mentor-wide window keeps whichever the mentee happened to book first and
    discards the other, and the second review is never even requested, because
    the request producer suppresses on this same predicate.
    """
    await world.review(await world.completed(world.offering_a, days_ago=1))

    response = await world.review(await world.completed(world.offering_b, days_ago=2))

    assert response.status_code == 201


async def test_the_terminal_refusal_wins_when_both_apply(world: World) -> None:  # noqa: F811
    """A review of this session is also a review of this offering.

    So once one exists both refusals are true, and the order they are checked in
    decides what a client is told. Reporting the retryable one would send them
    away for a month to retry something that can never succeed.
    """
    session_id = await world.completed(world.offering_a)
    await world.review(session_id)

    assert (await world.review(session_id)).json()["type"] == ALREADY


async def test_the_window_reopens_once_the_interval_has_passed(world: World) -> None:  # noqa: F811
    """The accepting half of the interval. Without it, a rule that refused
    everything would pass every test above."""
    first = (await world.review(await world.completed(world.offering_a, days_ago=1))).json()
    await world.age(first["id"], REVIEW_INTERVAL + dt.timedelta(days=1))

    response = await world.review(await world.completed(world.offering_a, days_ago=2))

    assert response.status_code == 201


async def test_a_withdrawn_review_still_holds_the_interval(world: World) -> None:  # noqa: F811
    """Withdrawal removes a review from what is published, not from what happened.

    If moderation reset the window, an author whose abusive review was taken
    down could write a replacement immediately — the incentive exactly inverted.
    """
    first = (await world.review(await world.completed(world.offering_a, days_ago=1))).json()
    async with world.engine.begin() as conn:
        await conn.execute(
            text("UPDATE reviews SET deleted_at = now() WHERE id = :i"), {"i": first["id"]}
        )

    response = await world.review(await world.completed(world.offering_a, days_ago=2))

    assert response.status_code == 409
    assert response.json()["type"] == TOO_SOON


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("communication_rating", "sublime"),
        ("valuable_rating", 6),
        ("valuable_rating", 0),
        ("nps_recommend_score", 0),
        ("nps_recommend_score", 11),
        ("public_review", ""),
        ("public_review", "   "),
    ],
)
async def test_a_body_off_its_scale_is_refused(world: World, field: str, value: Any) -> None:  # noqa: F811
    """`422`, at the boundary, before the column ever sees it.

    `"   "` is in the list because `Normalised` trims to `None` and a required
    field must then refuse it — whitespace is not a review.
    """
    session_id = await world.completed(world.offering_a)

    assert (await world.review(session_id, **{field: value})).status_code == 422


async def test_a_review_needs_a_token(world: World) -> None:  # noqa: F811
    session_id = await world.completed(world.offering_a)

    response = await world.client.post("/api/v1/reviews", json=BODY | {"session_id": session_id})

    assert response.status_code == 401


# --------------------------------------------------------------------------
# Correcting one
# --------------------------------------------------------------------------


async def test_a_typo_can_be_fixed_inside_the_window(world: World) -> None:  # noqa: F811
    review = (await world.review(await world.completed(world.offering_a))).json()

    response = await world.client.patch(
        f"/api/v1/reviews/{review['id']}",
        json={"public_review": "He showed me what a strong portfolio looks like."},
        headers=world.headers,
    )

    assert response.status_code == 200
    assert response.json()["public_review"].endswith("portfolio looks like.")


async def test_the_overall_rating_is_required(world: World) -> None:  # noqa: F811
    """Step 1's stars — the form will not advance without them."""
    session_id = await world.completed(world.offering_a)
    body = BODY | {"session_id": session_id}
    del body["overall_rating"]

    response = await world.client.post("/api/v1/reviews", json=body, headers=world.headers)

    assert response.status_code == 422
    assert any(e["pointer"] == "/overall_rating" for e in response.json()["errors"])


@pytest.mark.parametrize("value", [0, 6])
async def test_the_overall_rating_is_one_to_five(world: World, value: int) -> None:  # noqa: F811
    response = await world.review(await world.completed(world.offering_a), overall_rating=value)

    assert response.status_code == 422


async def test_the_overall_rating_comes_back_and_can_be_corrected(world: World) -> None:  # noqa: F811
    review = (await world.review(await world.completed(world.offering_a))).json()
    assert review["overall_rating"] == 4

    response = await world.client.patch(
        f"/api/v1/reviews/{review['id']}", json={"overall_rating": 5}, headers=world.headers
    )

    assert response.json()["overall_rating"] == 5
    assert response.json()["valuable_rating"] == 5


async def test_the_overall_rating_may_be_omitted_but_not_emptied(world: World) -> None:  # noqa: F811
    review = (await world.review(await world.completed(world.offering_a))).json()

    response = await world.client.patch(
        f"/api/v1/reviews/{review['id']}", json={"overall_rating": None}, headers=world.headers
    )

    assert response.status_code == 422


async def test_editable_until_is_when_the_window_shuts(world: World) -> None:  # noqa: F811
    """The client shows "you can edit it until …" from this, never from a
    hard-coded ten minutes."""
    review = (await world.review(await world.completed(world.offering_a))).json()

    until = dt.datetime.fromisoformat(review["editable_until"])

    assert until == dt.datetime.fromisoformat(review["created_at"]) + REVIEW_EDIT_WINDOW


async def test_the_author_reads_their_whole_review_back(world: World) -> None:  # noqa: F811
    """**What a reload needs to pre-fill step 2**, including the platform
    feedback — it is the author's own text, and only the author is served it."""
    review = (
        await world.review(
            await world.completed(world.offering_a), private_review="The join button hid"
        )
    ).json()

    response = await world.client.get(f"/api/v1/reviews/{review['id']}", headers=world.headers)

    assert response.status_code == 200
    body = response.json()
    assert body["private_review"] == "The join button hid"
    assert body["overall_rating"] == 4
    assert body["communication_rating"] == "great"
    assert body["nps_recommend_score"] == 9
    assert body["editable_until"] == review["editable_until"]


async def test_editable_until_is_null_once_the_window_has_shut(world: World) -> None:  # noqa: F811
    review = (await world.review(await world.completed(world.offering_a))).json()
    await world.age(review["id"], REVIEW_EDIT_WINDOW + dt.timedelta(minutes=1))

    response = await world.client.get(f"/api/v1/reviews/{review['id']}", headers=world.headers)

    assert response.status_code == 200
    assert response.json()["editable_until"] is None


async def test_the_mentor_it_is_about_cannot_read_it(world: World) -> None:  # noqa: F811
    """Scoped in the query: the subject gets `404`, and the platform feedback
    with it — while the author, asking for the same id, gets it back.

    **The token is shown to be the mentor's first** (#455). First sign-in
    (#178) turns an unknown token into a new user, who also gets `404`, so a
    `404` alone cannot tell "the mentor was refused" from "nobody was".
    """
    feedback = "The join button hid"
    review = (
        await world.review(await world.completed(world.offering_a), private_review=feedback)
    ).json()
    mentor_token = await token_for(world.engine, world.mentor)
    me = await world.client.get("/api/v1/me", headers=bearer(mentor_token))
    assert me.status_code == 200
    assert me.json()["id"] == str(world.mentor)

    as_mentor = await world.client.get(
        f"/api/v1/reviews/{review['id']}", headers=bearer(mentor_token)
    )
    absent = await world.client.get(f"/api/v1/reviews/{uuid4()}", headers=bearer(mentor_token))
    as_author = await world.client.get(f"/api/v1/reviews/{review['id']}", headers=world.headers)

    assert as_mentor.status_code == 404
    assert as_mentor.json() == absent.json(), "not yours must read exactly as absent"
    assert feedback not in as_mentor.text
    assert as_author.status_code == 200
    assert as_author.json()["private_review"] == feedback


async def test_the_window_follows_configuration(
    world: World,  # noqa: F811
    db_engine: AsyncEngine,
    api_storage: SupabaseStorage | None,
) -> None:
    """`REVIEW_EDIT_WINDOW_MINUTES` moves the guard and the field together."""
    app = build_api_app(
        db_engine, api_storage, Settings(_env_file=None, review_edit_window_minutes=30)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        review = (
            await client.post(
                "/api/v1/reviews",
                json=BODY | {"session_id": await world.completed(world.offering_a)},
                headers=world.headers,
            )
        ).json()
        await world.age(review["id"], dt.timedelta(minutes=15))

        response = await client.patch(
            f"/api/v1/reviews/{review['id']}", json={"overall_rating": 2}, headers=world.headers
        )

    assert response.status_code == 200
    created = dt.datetime.fromisoformat(response.json()["created_at"])
    until = dt.datetime.fromisoformat(response.json()["editable_until"])
    assert until == created + dt.timedelta(minutes=30)


async def test_the_window_shuts(world: World) -> None:  # noqa: F811
    review = (await world.review(await world.completed(world.offering_a))).json()
    await world.age(review["id"], REVIEW_EDIT_WINDOW + dt.timedelta(minutes=1))

    response = await world.client.patch(
        f"/api/v1/reviews/{review['id']}",
        json={"public_review": "Too late."},
        headers=world.headers,
    )

    assert response.status_code == 409


async def test_an_edit_never_postpones_the_next_review(world: World) -> None:  # noqa: F811
    """**The reason both windows read `created_at`.**

    `updated_at` moves on every edit, so an interval measured from it would
    restart each time — and a mentee who corrected a typo would wait a further
    thirty days without being told why.
    """
    first = (await world.review(await world.completed(world.offering_a, days_ago=1))).json()
    await world.age(first["id"], REVIEW_INTERVAL + dt.timedelta(days=1))
    await world.client.patch(
        f"/api/v1/reviews/{first['id']}",
        json={"public_review": "Edited long after the fact."},
        headers=world.headers,
    )

    response = await world.review(await world.completed(world.offering_a, days_ago=2))

    assert response.status_code in {201, 409}, "the edit must not have changed the answer"
    assert response.status_code == 201


async def test_an_edit_cannot_move_a_review_to_another_session(world: World) -> None:  # noqa: F811
    """`session_id` is identity, not content.

    Accepting it would make the ten-minute window a way to review an ineligible
    session: write one you may, then repoint it at one you may not.
    """
    review = (await world.review(await world.completed(world.offering_a))).json()
    elsewhere = await world.completed(world.offering_b, days_ago=3)

    response = await world.client.patch(
        f"/api/v1/reviews/{review['id']}",
        json={"session_id": elsewhere},
        headers=world.headers,
    )

    assert response.status_code == 200
    assert response.json()["session_id"] == review["session_id"]


async def test_somebody_elses_review_cannot_be_edited(world: World) -> None:  # noqa: F811
    """A **real** second user, and exactly `404`.

    A token minted for an `auth_id` with no `users` row is refused by
    `get_current_user` before `edit_review` is ever reached, so asserting
    `in {401, 404}` would pass on authentication and prove nothing about the
    scope — it would still pass with `reviewed_by` removed from the query.
    """
    review = (await world.review(await world.completed(world.offering_a))).json()
    intruder_auth = uuid4()
    async with world.engine.begin() as conn:
        await add_user(
            conn,
            f"intruder-{uuid4().hex[:8]}@example.test",
            auth_id=intruder_auth,
            first_name="Nosy",
            primary_role="mentee",
            timezone="Africa/Lagos",
        )

    response = await world.client.patch(
        f"/api/v1/reviews/{review['id']}",
        json={"public_review": "Mine now."},
        headers=bearer(api_token(intruder_auth)),
    )

    assert response.status_code == 404


async def test_a_withdrawn_review_cannot_be_edited_back(world: World) -> None:  # noqa: F811
    """The one place on this path where a soft delete changes the answer."""
    review = (await world.review(await world.completed(world.offering_a))).json()
    async with world.engine.begin() as conn:
        await conn.execute(
            text("UPDATE reviews SET deleted_at = now() WHERE id = :i"), {"i": review["id"]}
        )

    response = await world.client.patch(
        f"/api/v1/reviews/{review['id']}",
        json={"public_review": "Back from the dead."},
        headers=world.headers,
    )

    assert response.status_code == 404


# --------------------------------------------------------------------------
# What may be reviewed — the read that makes a 409 exceptional
# --------------------------------------------------------------------------


async def test_a_completed_session_is_offered(world: World) -> None:  # noqa: F811
    session_id = await world.completed(world.offering_a)

    offered = await world.offered()

    assert [row["session_id"] for row in offered] == [session_id]
    assert offered[0]["session_type_name"].startswith("CV review")


async def test_a_reviewed_session_stops_being_offered(world: World) -> None:  # noqa: F811
    await world.review(await world.completed(world.offering_a))

    assert await world.offered() == []


async def test_the_picker_and_the_write_agree(world: World) -> None:  # noqa: F811
    """**One predicate, and this is the test that says so.**

    A list that offered a session the write then refused would be two rules for
    one question, which is the shape non-negotiable #8 calls a defect. The
    interval suppresses the second session on the same offering, so it must not
    appear here either.
    """
    await world.review(await world.completed(world.offering_a, days_ago=1))
    suppressed = await world.completed(world.offering_a, days_ago=2)
    available = await world.completed(world.offering_b, days_ago=3)

    offered = {row["session_id"] for row in await world.offered()}
    assert available in offered
    assert suppressed not in offered
    assert (await world.review(suppressed)).status_code == 409


async def test_the_list_narrows_to_one_mentor(world: World) -> None:  # noqa: F811
    mine = await world.completed(world.offering_a)
    stranger = await make_public_mentor(world.engine, uuid4().hex[:8])
    async with world.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO sessions (mentor_id, mentee_id, starts_at, duration_minutes, status) "
                "VALUES (:m, :e, now() - interval '5 days', 45, 'completed')"
            ),
            {"m": stranger, "e": world.mentee},
        )

    assert [row["session_id"] for row in await world.offered(world.mentor)] == [mine]


async def test_a_migrated_session_with_no_offering_is_still_reviewable(world: World) -> None:  # noqa: F811
    """`sessions.session_type_id` is nullable, so the interval cannot compare.

    The *one review per session* rule still caps these at one apiece, which is
    the protection that matters — and refusing them outright would make every
    migrated session permanently unreviewable.
    """
    session_id = await world.completed(None, days_ago=4)

    assert session_id in {row["session_id"] for row in await world.offered()}
    assert (await world.review(session_id)).status_code == 201


async def test_the_list_comes_back_in_the_envelope(world: World) -> None:  # noqa: F811
    """Every list endpoint returns `Page`, including one that will never page.

    `schemas/common.py` states why: a bare array has nowhere to put pagination
    metadata, so adding it later is a breaking change for every client already
    parsing the array. This endpoint shipped one for exactly one review round,
    and this test is what stops the next one.
    """
    await world.completed(world.offering_a)

    body = (await world.client.get("/api/v1/me/reviewable-sessions", headers=world.headers)).json()

    assert set(body) == {"data", "next_cursor"}
    assert body["next_cursor"] is None


@pytest.mark.isolated_db
async def test_two_taps_produce_one_review(world: World, db_engine: AsyncEngine) -> None:  # noqa: F811
    """**The pre-check races, and the constraint is what actually decides.**

    Both writers pass `already_reviewed` while neither has committed, so the
    check cannot be the guard on its own: the second insert blocks on
    `uq_reviews_one_per_session_author` and fails the moment the first commits.
    Untranslated, that `IntegrityError` leaves as a `500` — it is not an
    `AppError`, so nothing maps it to a status.

    A phone on a bad connection is exactly the caller that double-taps, which is
    the reasoning booking gives for requiring an idempotency key. Reviews need
    no key, because the second attempt has nothing new to say — but it still has
    to be told so in a shape a client can branch on.

    At store level rather than through two HTTP calls: the interleaving has to be
    exact, and a `gather` of two requests would assert this on a coin flip.
    """
    session_id = await world.completed(world.offering_a)
    values: dict[str, Any] = {
        "session_id": UUID(session_id),
        "communication_rating": 3,
        "knowledge_rating": 3,
        "practicality_rating": 3,
        "support_rating": 3,
        "valuable_rating": 5,
        "nps_recommend_score": 9,
        "public_review": "Twice over.",
        "private_review": None,
    }
    now = dt.datetime.now(dt.UTC)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)

    async with factory() as first, factory() as second:
        await write_review(first, world.mentee, values, now)
        racing = asyncio.create_task(write_review(second, world.mentee, dict(values), now))
        await until_blocked(db_engine)
        await first.commit()
        with pytest.raises(AlreadyReviewedError):
            await racing

    async with db_engine.begin() as conn:
        written = (
            await conn.execute(
                text("SELECT count(*) FROM reviews WHERE session_id = :s"), {"s": session_id}
            )
        ).scalar_one()

    assert written == 1


async def test_a_migrated_review_suppresses_no_other_migrated_session(world: World) -> None:  # noqa: F811
    """**The picker and the writer must agree about NULL, and this is the pin.**

    `within_interval` is handed a *column* by the picker and a *value* by the
    writer. `col == col` is never true for two nulls; `col == None` renders
    `IS NULL` and matches every offering-less prior review. Left alone, the
    second migrated session is offered by the list and refused by the write with
    `review-interval-not-elapsed` — and the population that happens to is the
    migrated sessions, the ones with no offering to have a window about.

    Two sessions, not one: with a single offering-less session there is nothing
    for the first review to suppress and the divergence is invisible.
    """
    first = await world.completed(None, days_ago=4)
    second = await world.completed(None, days_ago=6)
    assert (await world.review(first)).status_code == 201

    offered = {row["session_id"] for row in await world.offered()}
    response = await world.review(second)

    assert second in offered, "the picker offers it"
    assert response.status_code == 201, "so the writer must accept it"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("public_review", None),
        ("public_review", "   "),
        ("valuable_rating", None),
        ("nps_recommend_score", None),
        ("communication_rating", None),
    ],
)
async def test_an_edit_may_omit_a_field_but_not_empty_it(
    world: World,  # noqa: F811
    field: str,
    value: Any,
) -> None:
    """`422` at the boundary, where the alternative is a `500` from the column.

    Every one of these is `NOT NULL`, so a null reaching the `UPDATE` raises
    `NotNullViolationError` — not an `AppError`, so nothing maps it and the
    caller gets a `500` for a request with a clean answer. Whitespace is the same
    case: `Normalised` trims it to null before validation, and `min_length`
    guards only the `str` branch of `str | None`.
    """
    review = (await world.review(await world.completed(world.offering_a))).json()

    response = await world.client.patch(
        f"/api/v1/reviews/{review['id']}", json={field: value}, headers=world.headers
    )

    assert response.status_code == 422


async def test_clearing_the_optional_feedback_is_still_allowed(world: World) -> None:  # noqa: F811
    """The counter-case, without which the guard above could refuse everything.

    `private_review` is the one genuinely nullable column, and clearing it is
    what the route means by "sending null clears it".
    """
    review = (
        await world.review(await world.completed(world.offering_a), private_review="Too long.")
    ).json()

    response = await world.client.patch(
        f"/api/v1/reviews/{review['id']}", json={"private_review": None}, headers=world.headers
    )

    assert response.status_code == 200


@pytest.mark.isolated_db
async def test_a_withdrawal_landing_mid_edit_wins(world: World, db_engine: AsyncEngine) -> None:  # noqa: F811
    """**The scope belongs in the UPDATE, not only in the SELECT before it.**

    Under READ COMMITTED a withdrawal can commit between the two statements, so
    an `UPDATE` keyed on the id alone would write to a review that is no longer
    editable — the row `test_a_withdrawn_review_cannot_be_edited_back` proves is
    unreachable through the normal path.

    Non-negotiable #5 puts the scope in the query on every write path, and this
    is the case that shows why that is not a formality.
    """
    review = (await world.review(await world.completed(world.offering_a))).json()
    factory = async_sessionmaker(db_engine, expire_on_commit=False)

    async with factory() as editor:
        await editor.execute(text("SELECT id FROM reviews WHERE id = :i"), {"i": review["id"]})
        async with db_engine.begin() as moderator:
            await moderator.execute(
                text("UPDATE reviews SET deleted_at = now() WHERE id = :i"), {"i": review["id"]}
            )
        with pytest.raises(NotFoundError):
            await edit_review(
                editor,
                world.mentee,
                UUID(review["id"]),
                {"public_review": "Snuck in."},
                dt.datetime.now(dt.UTC),
                REVIEW_EDIT_WINDOW,
            )

    async with db_engine.begin() as conn:
        stored = (
            await conn.execute(
                text("SELECT public_review FROM reviews WHERE id = :i"), {"i": review["id"]}
            )
        ).scalar_one()

    assert stored != "Snuck in."


async def test_the_mentor_is_told_a_review_landed(world: World) -> None:  # noqa: F811
    """**The one review message that is not the mentee's.**

    Decision 11's reasoning against telling the mentor was about the *ask* —
    "telling the subject it has been requested". This is the result, which is a
    change to their own public record, and they have a template for it.
    """
    session_id = await world.completed(world.offering_a)

    await world.review(session_id)

    async with world.engine.begin() as conn:
        rows = await conn.execute(
            text(
                "SELECT entity_id, payload FROM outbox_events WHERE event_type = 'review_received'"
            )
        )
        queued = [dict(row) for row in rows.mappings()]

    assert [row["entity_id"] for row in queued] == [UUID(session_id)]
    assert queued[0]["payload"]["recipient_id"] == str(world.mentor)


async def test_an_edit_does_not_tell_the_mentor_again(world: World) -> None:  # noqa: F811
    """A second email for a fixed comma is worse than a slightly early first one.

    The author has ten minutes to correct a typo, which is also why the message
    links rather than quoting: an email carrying the text would be stale the
    moment it was fixed.
    """
    review = (await world.review(await world.completed(world.offering_a))).json()

    await world.client.patch(
        f"/api/v1/reviews/{review['id']}",
        json={"public_review": "Fixed a typo."},
        headers=world.headers,
    )

    async with world.engine.begin() as conn:
        count = (
            await conn.execute(
                text("SELECT count(*) FROM outbox_events WHERE event_type = 'review_received'")
            )
        ).scalar_one()

    assert count == 1


async def test_a_refused_review_tells_nobody(world: World) -> None:  # noqa: F811
    """The enqueue is in the writing transaction, so a review that never existed
    cannot have been announced."""
    session_id = await world.completed(world.offering_a)
    await world.review(session_id)
    before = await world.review(session_id)

    async with world.engine.begin() as conn:
        count = (
            await conn.execute(
                text("SELECT count(*) FROM outbox_events WHERE event_type = 'review_received'")
            )
        ).scalar_one()

    assert before.status_code == 409
    assert count == 1


# --------------------------------------------------------------------------
# Finding your own reviews again — `GET /me/authored-reviews`
# --------------------------------------------------------------------------

AUTHORED = "/api/v1/me/authored-reviews"


async def a_second_mentors_session(world: World) -> tuple[UUID, str]:  # noqa: F811
    """A completed session of the world's mentee with a different mentor."""
    other = await make_public_mentor(world.engine, uuid4().hex[:8])
    return other, await world.completed(None, mentor=other, days_ago=2)


async def authored(world: World, query: str = "") -> dict[str, Any]:  # noqa: F811
    response = await world.client.get(f"{AUTHORED}{query}", headers=world.headers)
    assert response.status_code == 200, response.text
    return dict(response.json())


async def test_your_reviews_come_back_newest_first(world: World) -> None:  # noqa: F811
    first = (await world.review(await world.completed(world.offering_a))).json()
    second = (await world.review(await world.completed(world.offering_b))).json()

    rows = (await authored(world))["data"]

    assert [row["id"] for row in rows] == [second["id"], first["id"]]
    assert set(rows[0]) == {
        "id",
        "created_at",
        "editable_until",
        "session_id",
        "reviewed_for",
        "overall_rating",
        "public_review",
    }
    assert rows[0]["reviewed_for"] == str(world.mentor)
    assert rows[0]["overall_rating"] == 4
    assert rows[0]["editable_until"] == second["editable_until"]


async def test_somebody_elses_reviews_never_appear(world: World) -> None:  # noqa: F811
    """Scoped to the author in the query (non-negotiable #5)."""
    mine = (await world.review(await world.completed(world.offering_a))).json()
    stranger = uuid4()
    async with world.engine.begin() as conn:
        stranger_id = await add_user(
            conn,
            f"other-{stranger.hex[:8]}@example.test",
            auth_id=stranger,
            first_name="Ada",
            primary_role="mentee",
            timezone="Africa/Lagos",
        )
    theirs = await world.completed(None, mentee=stranger_id)
    strangers = await world.client.post(
        "/api/v1/reviews",
        json=BODY | {"session_id": theirs},
        headers=bearer(api_token(stranger)),
    )
    assert strangers.status_code == 201

    assert [row["id"] for row in (await authored(world))["data"]] == [mine["id"]]
    other_page = await world.client.get(AUTHORED, headers=bearer(api_token(stranger)))
    assert [row["id"] for row in other_page.json()["data"]] == [strangers.json()["id"]]


async def test_your_reviews_narrow_to_one_mentor(world: World) -> None:  # noqa: F811
    here = (await world.review(await world.completed(world.offering_a))).json()
    other, session_id = await a_second_mentors_session(world)
    there = (await world.review(session_id)).json()

    narrowed = (await authored(world, f"?mentor_id={other}"))["data"]

    assert [row["id"] for row in narrowed] == [there["id"]]
    assert narrowed[0]["reviewed_for"] == str(other)
    assert [row["id"] for row in (await authored(world, f"?mentor_id={world.mentor}"))["data"]] == [
        here["id"]
    ]


async def test_a_withdrawn_review_is_not_yours_to_find(world: World) -> None:  # noqa: F811
    review = (await world.review(await world.completed(world.offering_a))).json()
    live = (await world.review(await world.completed(world.offering_b, days_ago=2))).json()
    async with world.engine.begin() as conn:
        await conn.execute(
            text("UPDATE reviews SET deleted_at = now() WHERE id = :i"), {"i": review["id"]}
        )

    assert [row["id"] for row in (await authored(world))["data"]] == [live["id"]]


async def test_editable_until_shuts_on_the_list_too(world: World) -> None:  # noqa: F811
    review = (await world.review(await world.completed(world.offering_a))).json()
    await world.age(review["id"], REVIEW_EDIT_WINDOW + dt.timedelta(minutes=1))

    assert (await authored(world))["data"][0]["editable_until"] is None


async def test_your_reviews_page(world: World) -> None:  # noqa: F811
    await world.review(await world.completed(world.offering_a))
    await world.review(await world.completed(world.offering_b))

    first = await authored(world, "?limit=1")
    second = await authored(world, f"?limit=1&cursor={first['next_cursor']}")

    assert first["next_cursor"] is not None
    assert second["next_cursor"] is None
    assert first["data"][0]["id"] != second["data"][0]["id"]


async def test_the_page_size_has_a_hard_max(world: World) -> None:  # noqa: F811
    at_max = await world.client.get(f"{AUTHORED}?limit={MAX_PAGE_SIZE}", headers=world.headers)
    over = await world.client.get(f"{AUTHORED}?limit={MAX_PAGE_SIZE + 1}", headers=world.headers)

    assert at_max.status_code == 200
    assert over.status_code == 422
