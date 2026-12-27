"""Reviews about you, and reporting one.

**The two that matter are the refusals.** Reporting is a request for
adjudication, so the tests that carry weight are the ones proving a subject
cannot reach somebody else's review — and that filing changes nothing on the
public profile, which is what separates reporting from hiding.
"""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import (
    a_review,
    add_session,
    add_session_type,
    make_public_mentor,
)

from conftest import add_user, api_token, bearer

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

MINE = "/api/v1/me/reviews"


async def a_user(engine: AsyncEngine, auth_id: UUID, *, role: str = "mentee") -> UUID:
    async with engine.begin() as conn:
        return await add_user(
            conn,
            f"{auth_id}@example.com",
            auth_id=auth_id,
            first_name="Ada",
            last_name="Lovelace",
            primary_role=role,
            timezone="Africa/Lagos",
        )


async def report(
    client: httpx.AsyncClient, auth_id: UUID, review: UUID, reason: str = "abusive"
) -> httpx.Response:
    return await client.post(
        f"{MINE}/{review}/report",
        json={"reason": reason},
        headers=bearer(api_token(auth_id)),
    )


async def listed(client: httpx.AsyncClient, auth_id: UUID) -> Any:
    body = (await client.get(MINE, headers=bearer(api_token(auth_id)))).json()
    return body["data"]


# --------------------------------------------------------------------------
# Reporting — the refusals first
# --------------------------------------------------------------------------


async def test_a_review_about_somebody_else_is_a_404(
    db_engine: AsyncEngine, api_client: httpx.AsyncClient
) -> None:
    """**404, not 403.** Confirming the review exists would turn an
    authorization answer into a way to enumerate reviews — the same rule
    `require_admin` follows for a non-admin."""
    subject, author, stranger = uuid4(), uuid4(), uuid4()
    subject_id = await a_user(db_engine, subject, role="mentor")
    author_id = await a_user(db_engine, author)
    await a_user(db_engine, stranger)
    review = await a_review(db_engine, about=subject_id, by=author_id)

    assert (await report(api_client, stranger, review)).status_code == 404


async def test_the_author_cannot_report_their_own_review(
    db_engine: AsyncEngine, api_client: httpx.AsyncClient
) -> None:
    """An author who regrets a review withdraws it. Reporting is the subject's
    channel, and conflating them would let an author route their own text
    through moderation."""
    subject, author = uuid4(), uuid4()
    subject_id = await a_user(db_engine, subject, role="mentor")
    author_id = await a_user(db_engine, author)
    review = await a_review(db_engine, about=subject_id, by=author_id)

    assert (await report(api_client, author, review)).status_code == 404


async def test_an_unknown_review_is_a_404(
    db_engine: AsyncEngine, api_client: httpx.AsyncClient
) -> None:
    subject = uuid4()
    await a_user(db_engine, subject, role="mentor")

    assert (await report(api_client, subject, uuid4())).status_code == 404


async def test_reporting_twice_is_refused(
    db_engine: AsyncEngine, api_client: httpx.AsyncClient
) -> None:
    """A duplicate, not a second complaint — and a queue carrying both is
    adjudicated twice."""
    subject, author = uuid4(), uuid4()
    subject_id = await a_user(db_engine, subject, role="mentor")
    author_id = await a_user(db_engine, author)
    review = await a_review(db_engine, about=subject_id, by=author_id)
    await report(api_client, subject, review)

    assert (await report(api_client, subject, review, reason="spam")).status_code == 409


# --------------------------------------------------------------------------
# Reporting — the accepting case, and what it must not do
# --------------------------------------------------------------------------


async def test_the_subject_can_report_a_review_of_themselves(
    db_engine: AsyncEngine, api_client: httpx.AsyncClient
) -> None:
    subject, author = uuid4(), uuid4()
    subject_id = await a_user(db_engine, subject, role="mentor")
    author_id = await a_user(db_engine, author)
    review = await a_review(db_engine, about=subject_id, by=author_id)

    response = await report(api_client, subject, review, reason="factually_inaccurate")

    assert response.status_code == 201
    assert response.headers["Location"] == MINE
    body = response.json()
    assert body["reason"] == "factually_inaccurate"
    assert body["outcome"] is None
    assert body["resolved_at"] is None


async def test_reporting_does_not_hide_the_review(
    db_engine: AsyncEngine, api_client: httpx.AsyncClient
) -> None:
    """**The assertion that separates reporting from hiding.**

    If filing removed the review, a mentor could clear their profile one
    complaint at a time and the rating would mean nothing. It stays until an
    admin upholds the report.
    """
    subject, author = uuid4(), uuid4()
    subject_id = await a_user(db_engine, subject, role="mentor")
    author_id = await a_user(db_engine, author)
    review = await a_review(db_engine, about=subject_id, by=author_id)

    await report(api_client, subject, review)

    async with db_engine.begin() as conn:
        deleted = (
            await conn.execute(text("SELECT deleted_at FROM reviews WHERE id = :r"), {"r": review})
        ).scalar_one()

    assert deleted is None


async def test_a_withdrawn_review_is_still_reportable(
    db_engine: AsyncEngine, api_client: httpx.AsyncClient
) -> None:
    """It may have been withdrawn by its author rather than by moderation, and a
    subject who wants the record examined should not be blocked by the author
    having second-guessed themselves first."""
    subject, author = uuid4(), uuid4()
    subject_id = await a_user(db_engine, subject, role="mentor")
    author_id = await a_user(db_engine, author)
    review = await a_review(db_engine, about=subject_id, by=author_id)
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE reviews SET deleted_at = now() WHERE id = :r"), {"r": review}
        )

    assert (await report(api_client, subject, review)).status_code == 201


# --------------------------------------------------------------------------
# The subject's own list
# --------------------------------------------------------------------------


async def test_the_list_shows_only_reviews_about_you(
    db_engine: AsyncEngine, api_client: httpx.AsyncClient
) -> None:
    """Object-level scoping, in the query rather than after it."""
    subject, other, author = uuid4(), uuid4(), uuid4()
    subject_id = await a_user(db_engine, subject, role="mentor")
    other_id = await a_user(db_engine, other, role="mentor")
    author_id = await a_user(db_engine, author)
    await a_review(db_engine, about=subject_id, by=author_id, words="Yours.")
    await a_review(db_engine, about=other_id, by=author_id, words="Theirs.")

    assert [row["public_review"] for row in await listed(api_client, subject)] == ["Yours."]


async def test_a_withdrawn_review_is_visible_to_its_subject(
    db_engine: AsyncEngine, api_client: httpx.AsyncClient
) -> None:
    """**What the public list cannot show.** Absence is the point of withdrawal
    there; here the subject needs to see that it went."""
    subject, author = uuid4(), uuid4()
    subject_id = await a_user(db_engine, subject, role="mentor")
    author_id = await a_user(db_engine, author)
    review = await a_review(db_engine, about=subject_id, by=author_id)
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE reviews SET deleted_at = now() WHERE id = :r"), {"r": review}
        )

    rows = await listed(api_client, subject)

    assert [row["withdrawn"] for row in rows] == [True]


async def test_each_row_names_its_subject_and_session(
    db_engine: AsyncEngine, api_client: httpx.AsyncClient
) -> None:
    """`reviewed_for` and `session_id`, as `ReviewRead` carries them."""
    subject, author = uuid4(), uuid4()
    subject_id = await a_user(db_engine, subject, role="mentor")
    review = await a_review(db_engine, about=subject_id, by=await a_user(db_engine, author))

    row = (await listed(api_client, subject))[0]

    assert row["id"] == str(review)
    assert row["reviewed_for"] == str(subject_id)
    assert "session_id" in row
    assert row["session_id"] is None


async def test_the_badge_prefers_the_overall_rating(
    db_engine: AsyncEngine, api_client: httpx.AsyncClient
) -> None:
    """The same `review_value()` the public list shows — stars when a review
    has them, `valuable_rating` when it predates them."""
    subject, author = uuid4(), uuid4()
    subject_id = await a_user(db_engine, subject, role="mentor")
    review = await a_review(db_engine, about=subject_id, by=await a_user(db_engine, author))
    assert (await listed(api_client, subject))[0]["session_value"] == 5

    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE reviews SET overall_rating = 2 WHERE id = :i"), {"i": review}
        )

    assert (await listed(api_client, subject))[0]["session_value"] == 2


async def test_an_unreported_review_carries_no_report(
    db_engine: AsyncEngine, api_client: httpx.AsyncClient
) -> None:
    """Null is *not reported*, which is a different state from
    reported-and-dismissed — and a client renders them differently."""
    subject, author = uuid4(), uuid4()
    subject_id = await a_user(db_engine, subject, role="mentor")
    author_id = await a_user(db_engine, author)
    await a_review(db_engine, about=subject_id, by=author_id)

    assert (await listed(api_client, subject))[0]["report"] is None


async def test_a_reported_review_carries_its_report(
    db_engine: AsyncEngine, api_client: httpx.AsyncClient
) -> None:
    subject, author = uuid4(), uuid4()
    subject_id = await a_user(db_engine, subject, role="mentor")
    author_id = await a_user(db_engine, author)
    review = await a_review(db_engine, about=subject_id, by=author_id)
    await report(api_client, subject, review, reason="not_this_session")

    filed = (await listed(api_client, subject))[0]["report"]

    assert filed["reason"] == "not_this_session"
    assert filed["outcome"] is None


async def test_the_report_never_names_the_moderator(
    db_engine: AsyncEngine, api_client: httpx.AsyncClient
) -> None:
    """Naming the admin to the person they ruled against invites exactly the
    pressure moderation exists to absorb."""
    subject, author, admin = uuid4(), uuid4(), uuid4()
    subject_id = await a_user(db_engine, subject, role="mentor")
    author_id = await a_user(db_engine, author)
    admin_id = await a_user(db_engine, admin)
    review = await a_review(db_engine, about=subject_id, by=author_id)
    await report(api_client, subject, review)
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE review_reports SET resolved_at = now(), outcome = 'dismissed', "
                "resolved_by = :a WHERE review_id = :r"
            ),
            {"a": admin_id, "r": review},
        )

    filed = (await listed(api_client, subject))[0]["report"]

    assert filed["outcome"] == "dismissed"
    assert "resolved_by" not in filed


async def test_a_deleted_reviewer_stays_listed_without_their_identity(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The subject sees the same review a stranger does: kept, unattributed."""
    subject_auth = uuid4()
    subject = await a_user(db_engine, subject_auth, role="mentor")
    author = await a_user(db_engine, uuid4())
    await a_review(db_engine, about=subject, by=author, words="Useful.")
    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE users SET deleted_at = now() WHERE id = :u"), {"u": author})

    (row,) = await listed(api_client, subject_auth)

    assert row["public_review"] == "Useful."
    assert row["author_deleted"] is True
    assert row["author_first_name"] is None
    assert row["author_last_initial"] is None


async def a_reviewed_session(
    engine: AsyncEngine, review: UUID, *, mentor: UUID, mentee: UUID
) -> UUID:
    """Attach a completed session to a review, as a written one has."""
    session_id = await add_session(engine, mentor, mentee=mentee, participant=False)
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE reviews SET session_id = :s WHERE id = :r"), {"s": session_id, "r": review}
        )
    return UUID(str(session_id))


async def test_a_live_reviewers_session_is_named(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    subject_auth = uuid4()
    subject = await a_user(db_engine, subject_auth, role="mentor")
    author = await a_user(db_engine, uuid4())
    review = await a_review(db_engine, about=subject, by=author)
    session_id = await a_reviewed_session(db_engine, review, mentor=subject, mentee=author)

    (row,) = await listed(api_client, subject_auth)

    assert row["session_id"] == str(session_id)


async def test_a_deleted_reviewers_session_is_not_named(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """**The session would name them.** The mentor is a party to it, so its id
    leads straight to the reviewer the byline withholds — it goes with them."""
    subject_auth = uuid4()
    subject = await a_user(db_engine, subject_auth, role="mentor")
    author = await a_user(db_engine, uuid4())
    review = await a_review(db_engine, about=subject, by=author)
    await a_reviewed_session(db_engine, review, mentor=subject, mentee=author)
    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE users SET deleted_at = now() WHERE id = :u"), {"u": author})

    (row,) = await listed(api_client, subject_auth)

    assert row["author_deleted"] is True
    assert row["session_id"] is None


async def test_a_live_reviewer_is_named_to_the_subject(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    subject_auth = uuid4()
    subject = await a_user(db_engine, subject_auth, role="mentor")
    await a_review(db_engine, about=subject, by=await a_user(db_engine, uuid4()))

    (row,) = await listed(api_client, subject_auth)

    assert row["author_deleted"] is False
    assert row["author_first_name"] == "Ada"


# --------------------------------------------------------------------------
# The session type -- which offering each review was about (decision 251)
# --------------------------------------------------------------------------


async def a_mentor(engine: AsyncEngine) -> tuple[UUID, UUID]:
    """A mentor with a profile, which an offering needs; their id and auth id."""
    mentor = await make_public_mentor(engine, uuid4().hex[:8])
    async with engine.begin() as conn:
        auth_id = (
            await conn.execute(text("SELECT auth_id FROM users WHERE id = :u"), {"u": mentor})
        ).scalar_one()
    return mentor, UUID(str(auth_id))


async def of_type(engine: AsyncEngine, session_id: UUID, session_type: UUID) -> None:
    """Point a session at one offering, rather than whichever `add_session` finds."""
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE sessions SET session_type_id = :t WHERE id = :s"),
            {"t": session_type, "s": session_id},
        )


async def test_a_review_of_a_session_names_its_session_type(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Two reviews of two offerings, so a join reading the wrong session's
    type cannot pass by both rows naming the same one."""
    subject, subject_auth = await a_mentor(db_engine)
    cv = await add_session_type(db_engine, subject, name="CV review")
    essay = await add_session_type(db_engine, subject, name="Essay review")
    for offering, words in ((cv, "About the CV."), (essay, "About the essay.")):
        author = await a_user(db_engine, uuid4())
        review = await a_review(db_engine, about=subject, by=author, words=words)
        session_id = await a_reviewed_session(db_engine, review, mentor=subject, mentee=author)
        await of_type(db_engine, session_id, offering)

    rows = await listed(api_client, subject_auth)

    assert {row["public_review"]: row["session_type"] for row in rows} == {
        "About the CV.": {"id": str(cv), "name": "CV review"},
        "About the essay.": {"id": str(essay), "name": "Essay review"},
    }


async def test_a_review_without_a_session_has_no_session_type(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """A migrated review had no link to a session, so nothing says what it was about."""
    subject, subject_auth = await a_mentor(db_engine)
    await add_session_type(db_engine, subject, name="CV review")
    await a_review(db_engine, about=subject, by=await a_user(db_engine, uuid4()))

    (row,) = await listed(api_client, subject_auth)

    assert "session_type" in row
    assert row["session_type"] is None


async def test_a_withdrawn_review_still_names_its_session_type(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    subject, subject_auth = await a_mentor(db_engine)
    offering = await add_session_type(db_engine, subject, name="CV review")
    author = await a_user(db_engine, uuid4())
    review = await a_review(db_engine, about=subject, by=author)
    await a_reviewed_session(db_engine, review, mentor=subject, mentee=author)
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE reviews SET deleted_at = now() WHERE id = :r"), {"r": review}
        )

    (row,) = await listed(api_client, subject_auth)

    assert row["withdrawn"] is True
    assert row["session_type"] == {"id": str(offering), "name": "CV review"}


async def test_a_deleted_reviewers_review_still_names_its_session_type(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """**Unlike `session_id`.** The session would lead to the reviewer; the
    offering's name does not, and the public list shows it to everybody."""
    subject, subject_auth = await a_mentor(db_engine)
    offering = await add_session_type(db_engine, subject, name="CV review")
    author = await a_user(db_engine, uuid4())
    review = await a_review(db_engine, about=subject, by=author)
    await a_reviewed_session(db_engine, review, mentor=subject, mentee=author)
    async with db_engine.begin() as conn:
        await conn.execute(text("UPDATE users SET deleted_at = now() WHERE id = :u"), {"u": author})

    (row,) = await listed(api_client, subject_auth)

    assert row["session_id"] is None
    assert row["session_type"] == {"id": str(offering), "name": "CV review"}


async def test_the_session_type_is_what_the_public_list_says(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """**One answer to "what was this review about".** The subject's list and
    the public one are pinned together -- including after the offering is
    renamed and then retired, when both name it as it is now."""
    subject, subject_auth = await a_mentor(db_engine)
    cv = await add_session_type(db_engine, subject, name="CV review")
    essay = await add_session_type(db_engine, subject, name="Essay review")
    # Still bookable once `cv` is retired: a mentor with no offering left is
    # hidden from the public list altogether (#15).
    await add_session_type(db_engine, subject, name="Another offering")
    for offering in (cv, essay):
        author = await a_user(db_engine, uuid4())
        review = await a_review(db_engine, about=subject, by=author)
        await of_type(
            db_engine,
            await a_reviewed_session(db_engine, review, mentor=subject, mentee=author),
            offering,
        )
    await a_review(db_engine, about=subject, by=await a_user(db_engine, uuid4()))
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE session_types SET name = 'CV deep-dive', deleted_at = now() WHERE id = :t"
            ),
            {"t": cv},
        )

    public = (await api_client.get(f"/api/v1/mentors/{subject}/reviews")).json()["data"]
    own = await listed(api_client, subject_auth)

    assert {row["id"]: row["session_type"] for row in own} == {
        row["id"]: row["session_type"] for row in public
    }
    assert {"id": str(cv), "name": "CV deep-dive"} in [row["session_type"] for row in own]
    assert None in [row["session_type"] for row in own]


async def test_the_platform_feedback_never_reaches_the_subject(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    subject_auth = uuid4()
    subject = await a_user(db_engine, subject_auth, role="mentor")
    review = await a_review(db_engine, about=subject, by=await a_user(db_engine, uuid4()))
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE reviews SET private_review = 'For the platform.' WHERE id = :r"),
            {"r": review},
        )

    body = (await api_client.get(MINE, headers=bearer(api_token(subject_auth)))).text

    assert str(review) in body
    assert "private_review" not in body
    assert "For the platform." not in body


async def test_no_token_is_refused(api_client: httpx.AsyncClient) -> None:
    assert (await api_client.get(MINE)).status_code == 401
    assert (
        await api_client.post(f"{MINE}/{uuid4()}/report", json={"reason": "spam"})
    ).status_code == 401
