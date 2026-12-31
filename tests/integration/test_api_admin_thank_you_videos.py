"""Marketing's review of thank-you clips: the list, watching, approving,
rejecting and withdrawing (decision 372).

**What carries weight**: the gate (no token, no grant, every live grant), that
no answer ever carries the link's token or its digest, that a review is written
only from a reviewable status in the statement itself, and that a withdrawal
deletes the clip at the host **before** the row changes, so a host failure
leaves everything as it was. Mux is the real adapter over a mock transport.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID, uuid4

import jwt
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from tests.integration.helpers.api_admin_credit_reads import an_admin
from tests.integration.helpers.api_admin_credits import a_user
from tests.integration.helpers.outbox_emailit_tags import tag_rows
from tests.integration.thank_you_fakes import (  # noqa: F401 - wired_fixture is a fixture
    Invite,
    Wired,
    an_invite,
    row,
    wired_fixture,
)
from tests.unit.helpers.video_host import PUBLIC_PEM

from app.domain.enums import ThankYouInviteStatus
from app.domain.thank_you_videos import (
    ADMIN_PLAYBACK_LIFETIME,
    APPROVED_TAG,
    REVIEW_REASON_MAX_LENGTH,
)
from app.infra.clients.video_host import MuxVideoHost
from app.infra.db.engine import create_session_factory
from app.infra.db.outbox import THANK_YOU_INVITE
from app.infra.db.thank_you_video_store import (
    lock_clip_assets,
    lock_clip_state,
    lock_for_withdrawal,
    review,
)
from conftest import PROBLEM_JSON, api_token, bearer

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

LIST = "/api/v1/admin/thank-you-videos"

#: Every route, as (method, action under an invite; ``None`` is the list).
ROUTES = [
    ("GET", None),
    ("GET", ""),
    ("GET", "playback"),
    ("POST", "approve"),
    ("POST", "reject"),
    ("POST", "withdraw"),
]
NOT_REVIEWABLE = "/problems/video-not-reviewable"

#: Every field a listed invite carries, and nothing else: no token, no digest,
#: no host ids but the one the watch endpoint signs.
FIELDS = {
    "id",
    "campaign",
    "status",
    "mentee_id",
    "mentee_first_name",
    "mentee_last_name",
    "mentor_id",
    "mentor_first_name",
    "mentor_last_name",
    "consent_at",
    "consent_version",
    "duration_seconds",
    "has_clip",
    "created_at",
    "updated_at",
    "reviewed_by",
    "reviewed_at",
    "review_reason",
    "last_reminded_at",
}


def at(invite: Invite, action: str) -> str:
    """An invite's route; ``""`` is the invite itself."""
    return f"{LIST}/{invite.id}" + (f"/{action}" if action else "")


async def a_reviewer(engine: AsyncEngine) -> tuple[dict[str, str], UUID]:
    """An admin's headers and their user id."""
    auth = uuid4()
    user = await a_user(engine, auth, role="limited_access")
    return bearer(api_token(auth)), user


async def listed(wired: Wired, headers: dict[str, str], **params: Any) -> dict[str, Any]:
    response = await wired.client.get(LIST, params=params, headers=headers)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


# --------------------------------------------------------------------------
# Who may use it
# --------------------------------------------------------------------------


@pytest.mark.parametrize(("method", "action"), ROUTES)
async def test_a_caller_without_a_token_is_refused(
    wired: Wired, db_engine: AsyncEngine, method: str, action: str | None
) -> None:
    invite = await an_invite(db_engine, status="uploaded")
    url = LIST if action is None else at(invite, action)

    assert (await wired.client.request(method, url)).status_code == 401


@pytest.mark.parametrize(("method", "action"), ROUTES)
@pytest.mark.parametrize("revoked", [False, True])
async def test_a_caller_without_a_live_grant_gets_404_and_changes_nothing(
    wired: Wired, db_engine: AsyncEngine, method: str, action: str | None, revoked: bool
) -> None:
    auth = uuid4()
    await a_user(db_engine, auth, role="super_admin" if revoked else None, revoked=revoked)
    invite = await an_invite(db_engine, status="uploaded")
    url = LIST if action is None else at(invite, action)

    response = await wired.client.request(method, url, headers=bearer(api_token(auth)))

    assert response.status_code == 404
    after = await row(db_engine, invite.id)
    assert (after["status"], after["video_asset_id"]) == ("uploaded", "old-asset")
    assert wired.mux.deleted == []


@pytest.mark.parametrize("role", ["limited_access", "mentor_approval", "super_admin"])
async def test_every_live_grant_may_review(wired: Wired, db_engine: AsyncEngine, role: str) -> None:
    """Marketing staff hold whichever grant they were given; all may review."""
    headers = await an_admin(db_engine, role)
    invite = await an_invite(db_engine, status="uploaded")

    assert [item["id"] for item in (await listed(wired, headers))["data"]] == [str(invite.id)]
    assert (await wired.client.get(at(invite, "playback"), headers=headers)).status_code == 200
    assert (await wired.client.post(at(invite, "approve"), headers=headers)).status_code == 200


# --------------------------------------------------------------------------
# The list
# --------------------------------------------------------------------------


async def test_the_list_names_both_people_and_never_the_token(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine, status="uploaded")

    response = await wired.client.get(LIST, headers=headers)

    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "private, no-store"
    (item,) = response.json()["data"]
    assert set(item) == FIELDS
    assert item["id"] == str(invite.id)
    assert item["campaign"] == "thank-you-2026"
    assert item["status"] == "uploaded"
    assert (item["mentee_first_name"], item["mentee_last_name"]) == ("Amaka", "Okafor")
    assert (item["mentor_first_name"], item["mentor_last_name"]) == ("Tunde", "Bello")
    assert item["mentee_id"] == str(invite.mentee_id)
    assert item["mentor_id"] == str(invite.mentor_id)
    assert item["consent_version"] == "v0"
    assert item["consent_at"] is not None
    assert item["duration_seconds"] == 42
    assert item["has_clip"] is True
    assert item["reviewed_by"] is None
    assert item["review_reason"] is None
    digest = hashlib.sha256(invite.token.encode()).hexdigest()
    for secret in (invite.token, digest, "old-asset", "old-upload", "old-playback"):
        assert secret not in response.text


async def test_the_list_filters_by_status_and_campaign(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    headers = await an_admin(db_engine)
    waiting = await an_invite(db_engine)
    received = await an_invite(db_engine, status="uploaded")
    approved = await an_invite(db_engine, status="approved")
    other = await an_invite(db_engine, status="uploaded", campaign="thank-you-2027")

    def ids(body: dict[str, Any]) -> list[str]:
        return [item["id"] for item in body["data"]]

    assert ids(await listed(wired, headers)) == [
        str(waiting.id),
        str(received.id),
        str(approved.id),
    ]
    assert ids(await listed(wired, headers, status="uploaded")) == [str(received.id)]
    assert ids(await listed(wired, headers, status="invited")) == [str(waiting.id)]
    assert ids(await listed(wired, headers, campaign="thank-you-2027")) == [str(other.id)]
    assert (await listed(wired, headers))["data"][0]["has_clip"] is False


async def test_the_list_pages_by_cursor(wired: Wired, db_engine: AsyncEngine) -> None:
    headers = await an_admin(db_engine)
    first, second, third = [await an_invite(db_engine) for _ in range(3)]

    one = await listed(wired, headers, limit=2)
    two = await listed(wired, headers, limit=2, cursor=one["next_cursor"])

    assert [item["id"] for item in one["data"]] == [str(first.id), str(second.id)]
    assert [item["id"] for item in two["data"]] == [str(third.id)]
    assert two["next_cursor"] is None


@pytest.mark.parametrize(
    "params",
    [{"cursor": "not-a-cursor"}, {"status": "lost"}, {"limit": "0"}, {"campaign": ""}],
    ids=["cursor", "status", "limit", "campaign"],
)
async def test_a_malformed_query_is_a_422(
    wired: Wired, db_engine: AsyncEngine, params: dict[str, str]
) -> None:
    headers = await an_admin(db_engine)

    assert (await wired.client.get(LIST, params=params, headers=headers)).status_code == 422


# --------------------------------------------------------------------------
# Watching a clip
# --------------------------------------------------------------------------


async def test_one_invite_reads_as_a_list_row_for_a_deep_link(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine, status="uploaded", campaign="ty-one-read")

    response = await wired.client.get(at(invite, ""), headers=headers)

    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "private, no-store"
    page = await listed(wired, headers, campaign="ty-one-read")
    assert response.json() == page["data"][0]
    assert (await wired.client.get(f"{LIST}/{uuid4()}", headers=headers)).status_code == 404
    await soft_delete(db_engine, invite.mentee_id)
    assert (await wired.client.get(at(invite, ""), headers=headers)).status_code == 404


@pytest.mark.parametrize("status", ["uploaded", "approved", "rejected"])
async def test_a_reviewer_gets_a_short_lived_signed_token_for_the_clip(
    wired: Wired, db_engine: AsyncEngine, status: str
) -> None:
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine, status=status)
    before = dt.datetime.now(dt.UTC)

    response = await wired.client.get(at(invite, "playback"), headers=headers)
    after = dt.datetime.now(dt.UTC)

    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "private, no-store"
    body = response.json()
    assert body["playback_id"] == "old-playback"
    claims = jwt.decode(body["token"], PUBLIC_PEM, algorithms=["RS256"], audience="v")
    assert claims["sub"] == "old-playback"
    expires = dt.datetime.fromisoformat(body["expires_at"])
    # Never later than the token itself stops playing.
    stops = dt.datetime.fromtimestamp(claims["exp"], dt.UTC)
    assert dt.timedelta(0) <= stops - expires <= dt.timedelta(seconds=2)
    # Minutes, never the host's hour or day. The upper bound allows the time
    # the request itself took, so a slow host cannot fail it.
    lifetime = expires - before
    assert ADMIN_PLAYBACK_LIFETIME - dt.timedelta(seconds=5) <= lifetime
    assert lifetime <= ADMIN_PLAYBACK_LIFETIME + (after - before) + dt.timedelta(seconds=1)
    assert dt.timedelta(minutes=15) >= ADMIN_PLAYBACK_LIFETIME


@pytest.mark.parametrize("status", ["invited", "withdrawn"])
async def test_there_is_nothing_to_watch_without_a_live_clip(
    wired: Wired, db_engine: AsyncEngine, status: str
) -> None:
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine, status="uploaded")
    if status == "withdrawn":
        assert (await wired.client.post(at(invite, "withdraw"), headers=headers)).status_code == 200
    else:
        invite = await an_invite(db_engine)

    response = await wired.client.get(at(invite, "playback"), headers=headers)

    assert response.status_code == 404
    assert "token" not in response.json()


async def test_an_unknown_invite_has_nothing_to_watch(wired: Wired, db_engine: AsyncEngine) -> None:
    headers = await an_admin(db_engine)

    response = await wired.client.get(f"{LIST}/{uuid4()}/playback", headers=headers)

    assert response.status_code == 404


# --------------------------------------------------------------------------
# Approving and rejecting
# --------------------------------------------------------------------------


@pytest.mark.parametrize(("action", "verdict"), [("approve", "approved"), ("reject", "rejected")])
async def test_a_review_records_the_verdict_the_reviewer_and_the_reason(
    wired: Wired, db_engine: AsyncEngine, action: str, verdict: str
) -> None:
    headers, reviewer = await a_reviewer(db_engine)
    invite = await an_invite(db_engine, status="uploaded")
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE thank_you_video_invites SET reviewed_at = NULL WHERE id = :i"),
            {"i": invite.id},
        )

    response = await wired.client.post(
        at(invite, action), json={"reason": "  Lovely, clear sound.  "}, headers=headers
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == FIELDS
    assert (body["status"], body["reviewed_by"]) == (verdict, str(reviewer))
    assert body["review_reason"] == "Lovely, clear sound."
    stored = await row(db_engine, invite.id)
    assert stored["status"] == verdict
    assert stored["reviewed_by"] == reviewer
    assert stored["reviewed_at"] is not None
    assert stored["review_reason"] == "Lovely, clear sound."
    # A review touches nothing at the host.
    assert stored["video_asset_id"] == "old-asset"
    assert wired.mux.deleted == []


async def test_a_verdict_can_be_switched_and_the_old_reason_never_rides_the_new_one(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    first = await an_admin(db_engine)
    second, second_id = await a_reviewer(db_engine)
    invite = await an_invite(db_engine, status="uploaded")
    approved = await wired.client.post(
        at(invite, "approve"), json={"reason": "Great"}, headers=first
    )
    assert approved.status_code == 200, approved.text

    rejected = await wired.client.post(at(invite, "reject"), headers=second)

    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "rejected"
    assert rejected.json()["review_reason"] is None
    assert rejected.json()["reviewed_by"] == str(second_id)
    back = await wired.client.post(at(invite, "approve"), json={"reason": "   "}, headers=first)
    assert (back.json()["status"], back.json()["review_reason"]) == ("approved", None)


@pytest.mark.parametrize("action", ["approve", "reject"])
@pytest.mark.parametrize("status", ["invited", "withdrawn"])
async def test_only_a_received_clip_can_be_reviewed(
    wired: Wired, db_engine: AsyncEngine, action: str, status: str
) -> None:
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine, status=status)

    response = await wired.client.post(at(invite, action), json={"reason": "x"}, headers=headers)

    assert response.status_code == 409, response.text
    assert response.headers["content-type"].startswith(PROBLEM_JSON)
    assert response.json()["type"] == NOT_REVIEWABLE
    stored = await row(db_engine, invite.id)
    assert (stored["status"], stored["reviewed_by"], stored["review_reason"]) == (
        status,
        None,
        None,
    )


@pytest.mark.parametrize("action", ["approve", "reject", "withdraw"])
async def test_an_unknown_invite_is_a_404(
    wired: Wired, db_engine: AsyncEngine, action: str
) -> None:
    headers = await an_admin(db_engine)

    response = await wired.client.post(f"{LIST}/{uuid4()}/{action}", headers=headers)

    assert response.status_code == 404


async def test_a_reason_over_the_limit_is_a_422_and_writes_nothing(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine, status="uploaded")
    longest = "x" * REVIEW_REASON_MAX_LENGTH

    too_long = await wired.client.post(
        at(invite, "approve"), json={"reason": longest + "x"}, headers=headers
    )
    assert too_long.status_code == 422
    assert (await row(db_engine, invite.id))["status"] == "uploaded"

    fits = await wired.client.post(at(invite, "approve"), json={"reason": longest}, headers=headers)
    assert fits.status_code == 200, fits.text
    assert fits.json()["review_reason"] == longest


@pytest.mark.parametrize("action", ["approve", "reject"])
async def test_an_unknown_key_is_a_422_and_keeps_the_reason(
    wired: Wired, db_engine: AsyncEngine, action: str
) -> None:
    """A typo must not pass as "no reason" and wipe the one stored."""
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine, status="uploaded")
    kept = await wired.client.post(at(invite, "approve"), json={"reason": "Kept"}, headers=headers)
    assert kept.status_code == 200, kept.text
    before = await row(db_engine, invite.id)

    typo = await wired.client.post(at(invite, action), json={"reasons": "x"}, headers=headers)

    assert typo.status_code == 422, typo.text
    assert await row(db_engine, invite.id) == before
    assert before["review_reason"] == "Kept"


@pytest.mark.parametrize("bad", ["", "x" * (REVIEW_REASON_MAX_LENGTH + 1)], ids=["empty", "long"])
async def test_the_database_refuses_a_reason_past_the_limit_or_empty(
    db_engine: AsyncEngine, bad: str
) -> None:
    """The bound holds for writers that bypass the API too."""
    invite = await an_invite(db_engine, status="uploaded")
    with pytest.raises(IntegrityError, match="review_reason_length"):
        async with db_engine.begin() as conn:
            await conn.execute(
                text("UPDATE thank_you_video_invites SET review_reason = :r WHERE id = :i"),
                {"r": bad, "i": invite.id},
            )


async def test_a_review_is_conditional_in_the_statement(db_engine: AsyncEngine) -> None:
    """A review that lost a race to a withdrawal writes nothing: the status
    is checked by the `UPDATE`, not read beforehand."""
    invite = await an_invite(db_engine, status="withdrawn")
    reviewer = await a_user(db_engine, uuid4(), role="super_admin")
    factory = create_session_factory(db_engine)
    async with factory() as session:
        written = await review(
            session,
            invite.id,
            verdict=ThankYouInviteStatus.APPROVED,
            reviewer=reviewer,
            reason=None,
        )
        await session.commit()

    assert written is None
    assert (await row(db_engine, invite.id))["status"] == "withdrawn"


# --------------------------------------------------------------------------
# Withdrawing
# --------------------------------------------------------------------------


async def soft_delete(engine: AsyncEngine, user_id: UUID) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE users SET deleted_at = now() WHERE id = :u"), {"u": user_id}
        )


@pytest.mark.parametrize("gone", ["mentee", "mentor"])
async def test_a_deleted_persons_clip_is_not_listed_watched_or_judged(
    wired: Wired, db_engine: AsyncEngine, gone: str
) -> None:
    headers = await an_admin(db_engine)
    kept = await an_invite(db_engine, status="uploaded", campaign="ty-live-check")
    hidden = await an_invite(db_engine, status="uploaded", campaign="ty-live-check")
    await soft_delete(db_engine, hidden.mentee_id if gone == "mentee" else hidden.mentor_id)

    page = await listed(wired, headers, campaign="ty-live-check")
    assert [item["id"] for item in page["data"]] == [str(kept.id)]
    assert (await wired.client.get(at(hidden, "playback"), headers=headers)).status_code == 404
    assert (await wired.client.get(at(kept, "playback"), headers=headers)).status_code == 200
    for action in ("approve", "reject"):
        response = await wired.client.post(at(hidden, action), headers=headers)
        assert response.status_code == 404, response.text
    assert (await row(db_engine, hidden.id))["status"] == "uploaded"
    assert (await wired.client.post(at(kept, "approve"), headers=headers)).status_code == 200

    # Withdrawal still reaches the deleted person's clip, so it can be removed.
    response = await wired.client.post(at(hidden, "withdraw"), headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "withdrawn"
    # A deleted mentee has no id to credit; a deleted mentor's mentee still does.
    expected = None if gone == "mentee" else str(hidden.mentee_id)
    assert response.json()["mentee_id"] == expected
    assert wired.mux.deleted == ["old-asset"]


@pytest.mark.parametrize("status", ["uploaded", "approved", "rejected"])
async def test_a_withdrawal_deletes_the_clip_at_the_host_then_closes_the_invite(
    wired: Wired, db_engine: AsyncEngine, status: str
) -> None:
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine, status=status)

    response = await wired.client.post(at(invite, "withdraw"), headers=headers)

    assert response.status_code == 200, response.text
    assert set(response.json()) == FIELDS
    assert (response.json()["status"], response.json()["has_clip"]) == ("withdrawn", False)
    assert wired.mux.deleted == ["old-asset"]
    stored = await row(db_engine, invite.id)
    assert stored["status"] == "withdrawn"
    assert (stored["video_upload_id"], stored["video_asset_id"], stored["video_playback_id"]) == (
        None,
        None,
        None,
    )
    # The consent stays as evidence of what was agreed.
    assert stored["consent_version"] == "v0"
    # And the link opens nothing any more.
    page = await wired.client.get(f"/api/v1/thank-you-videos/invites/{invite.token}")
    assert page.status_code == 404


async def test_a_clip_that_arrives_while_the_host_answers_is_deleted_too(
    wired: Wired, db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The invite is not held locked across the host's call, so the withdrawal
    looks again before it forgets the clip."""
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine, status="uploaded")
    loop = asyncio.get_running_loop()
    real = MuxVideoHost.delete_asset

    async def a_new_clip() -> None:
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE thank_you_video_invites SET video_asset_id = 'new-asset' "
                    "WHERE id = :i AND video_asset_id = 'old-asset'"
                ),
                {"i": invite.id},
            )

    def slow(self: MuxVideoHost, asset_id: str) -> None:
        asyncio.run_coroutine_threadsafe(a_new_clip(), loop).result(10)
        real(self, asset_id)

    monkeypatch.setattr(MuxVideoHost, "delete_asset", slow)
    response = await wired.client.post(at(invite, "withdraw"), headers=headers)

    assert response.status_code == 200, response.text
    assert wired.mux.deleted == ["old-asset", "new-asset"]
    assert (await row(db_engine, invite.id))["video_asset_id"] is None


async def test_an_invite_with_no_clip_is_withdrawn_without_calling_the_host(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine)
    started = await wired.client.post(
        f"/api/v1/thank-you-videos/invites/{invite.token}/upload",
        json={"consent": True, "consent_version": "v1"},
    )
    assert started.status_code == 200, started.text

    response = await wired.client.post(at(invite, "withdraw"), headers=headers)

    assert response.status_code == 200, response.text
    assert wired.mux.deleted == []
    stored = await row(db_engine, invite.id)
    # The upload in flight is forgotten: its clip is deleted when it arrives.
    assert (stored["status"], stored["video_upload_id"]) == ("withdrawn", None)


async def test_a_host_failure_is_a_502_and_leaves_the_invite_as_it_was(
    wired: Wired, db_engine: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine, status="approved")
    before = await row(db_engine, invite.id)
    wired.mux.failing = True

    with caplog.at_level(logging.ERROR):
        failed = await wired.client.post(at(invite, "withdraw"), headers=headers)

    assert failed.status_code == 502, failed.text
    # The answer names neither the clip nor the host's request; the log does.
    assert "old-asset" not in failed.text
    assert "/assets" not in failed.text
    (noted,) = [r for r in caplog.records if r.getMessage() == "thank-you clip not withdrawn"]
    assert noted.__dict__["video_asset_id"] == "old-asset"
    assert noted.__dict__["invite_id"] == str(invite.id)
    assert await row(db_engine, invite.id) == before
    wired.mux.failing = False
    retried = await wired.client.post(at(invite, "withdraw"), headers=headers)
    assert retried.status_code == 200, retried.text
    assert wired.mux.deleted == ["old-asset"]


async def test_a_second_withdrawal_changes_nothing_and_calls_nobody(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine, status="uploaded")
    assert (await wired.client.post(at(invite, "withdraw"), headers=headers)).status_code == 200
    after_first = await row(db_engine, invite.id)

    again = await wired.client.post(at(invite, "withdraw"), headers=headers)

    assert again.status_code == 200, again.text
    assert again.json()["status"] == "withdrawn"
    assert wired.mux.deleted == ["old-asset"]
    assert await row(db_engine, invite.id) == after_first


async def _withdrawal_holds(session: AsyncSession, invite: Invite) -> Any:
    return await lock_for_withdrawal(session, invite.id)


async def _purge_holds(session: AsyncSession, invite: Invite) -> Any:
    return await lock_clip_assets(session, invite.mentee_id)


@pytest.mark.isolated_db
@pytest.mark.parametrize(
    ("holder", "status", "held"),
    [
        (_withdrawal_holds, "uploaded", ("uploaded", "old-asset")),
        (_purge_holds, "uploaded", ["old-asset"]),
        # An upload in flight has no asset yet; its READY must still wait.
        (_purge_holds, "invited", []),
    ],
    ids=["withdrawal", "purge", "purge-upload-in-flight"],
)
async def test_the_withdrawal_and_the_purge_hold_the_invite_against_the_webhook(
    db_engine: AsyncEngine,
    holder: Callable[[AsyncSession, Invite], Awaitable[Any]],
    status: str,
    held: Any,
) -> None:
    """The purge holds it from before the host is called until its write
    commits, a withdrawal while it decides and writes: the webhook waits."""
    invite = await an_invite(db_engine, status=status)
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE thank_you_video_invites "
                "SET video_provider = 'mux', video_upload_id = 'up-1' WHERE id = :i"
            ),
            {"i": invite.id},
        )
    factory = create_session_factory(db_engine)
    async with factory() as holding, factory() as webhook:
        assert await holder(holding, invite) == held
        await webhook.execute(text("SET LOCAL lock_timeout = '200ms'"))
        with pytest.raises(DBAPIError, match="lock timeout"):
            await lock_clip_state(webhook, invite.id)
        await webhook.rollback()
        await holding.rollback()
    async with factory() as free:
        assert await lock_clip_state(free, invite.id) is not None


@pytest.mark.parametrize("secret", ["reason", "name", "first_name", "email", "token"])
async def test_no_log_line_holds_the_reason_or_a_name(
    wired: Wired, db_engine: AsyncEngine, caplog: pytest.LogCaptureFixture, secret: str
) -> None:
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine, status="uploaded")
    reason = "She mentions her sister Ngozi by name"

    with caplog.at_level(logging.DEBUG):
        await wired.client.post(at(invite, "reject"), json={"reason": reason}, headers=headers)
        await wired.client.post(at(invite, "withdraw"), headers=headers)

    logged = " ".join(
        str(record.__dict__) for record in caplog.records if record.name.startswith("app.")
    )
    assert "thank-you clip reviewed" in logged
    assert "thank-you clip withdrawn" in logged
    value = {
        "reason": reason,
        "name": "Ngozi",
        "first_name": "Amaka",
        "email": invite.mentee_email,
        "token": invite.token,
    }[secret]
    assert value not in logged


# --------------------------------------------------------------------------
# The approved tag at Emailit (the first-five bonus counts it)
# --------------------------------------------------------------------------


def approved_tag(invite: Invite, *, remove: bool = False) -> dict[str, Any]:
    """The payload of the tag row an invite's verdict queues."""
    payload: dict[str, Any] = {"recipient_id": str(invite.mentee_id), "tag": APPROVED_TAG}
    return payload | ({"remove": True} if remove else {})


async def test_approving_tags_the_mentee_video_approved_in_the_verdict_s_transaction(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine, status="uploaded")

    response = await wired.client.post(at(invite, "approve"), headers=headers)

    assert response.status_code == 200, response.text
    (tag,) = await tag_rows(db_engine)
    assert (tag["entity_type"], tag["entity_id"]) == (THANK_YOU_INVITE, invite.id)
    assert tag["payload"] == approved_tag(invite)
    assert wired.audiences.tags == [(invite.mentee_email, (APPROVED_TAG,))]


@pytest.mark.parametrize("action", ["reject", "withdraw"])
async def test_leaving_approved_untags_the_mentee(
    wired: Wired, db_engine: AsyncEngine, action: str
) -> None:
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine, status="approved")

    response = await wired.client.post(at(invite, action), headers=headers)

    assert response.status_code == 200, response.text
    (tag,) = await tag_rows(db_engine)
    assert tag["payload"] == approved_tag(invite, remove=True)
    assert wired.audiences.untagged == [(invite.mentee_email, (APPROVED_TAG,))]
    assert wired.audiences.tags == []


@pytest.mark.parametrize(
    ("status", "action"),
    [
        ("approved", "approve"),
        ("uploaded", "reject"),
        ("rejected", "reject"),
        ("uploaded", "withdraw"),
        ("withdrawn", "withdraw"),
    ],
)
async def test_a_verdict_that_neither_enters_nor_leaves_approved_queues_no_tag(
    wired: Wired, db_engine: AsyncEngine, status: str, action: str
) -> None:
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine, status=status)

    response = await wired.client.post(at(invite, action), headers=headers)

    assert response.status_code == 200, response.text
    assert await tag_rows(db_engine) == []
    assert wired.audiences.calls == []


async def test_approve_reject_approve_leaves_the_tag_added_last(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine, status="uploaded")

    for action in ("approve", "reject", "approve"):
        response = await wired.client.post(at(invite, action), headers=headers)
        assert response.status_code == 200, response.text

    assert [t["payload"] for t in await tag_rows(db_engine)] == [
        approved_tag(invite),
        approved_tag(invite, remove=True),
        approved_tag(invite),
    ]
    assert wired.audiences.calls == ["tag_contact", "untag_contact", "tag_contact"]


async def test_a_deleted_mentee_is_never_tagged_but_is_untagged(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    """A soft-deleted contact keeps its Emailit tags until the purge, so an
    approved clip withdrawn now must still take the tag away."""
    headers = await an_admin(db_engine)
    judged = await an_invite(db_engine, status="uploaded")
    approved = await an_invite(db_engine, status="approved")
    for invite in (judged, approved):
        await soft_delete(db_engine, invite.mentee_id)

    assert (await wired.client.post(at(judged, "approve"), headers=headers)).status_code == 404
    response = await wired.client.post(at(approved, "withdraw"), headers=headers)

    assert response.status_code == 200, response.text
    (tag,) = await tag_rows(db_engine)
    assert tag["payload"] == approved_tag(approved, remove=True)
    assert wired.audiences.untagged == [(approved.mentee_email, (APPROVED_TAG,))]
    assert wired.audiences.tags == []


@pytest.mark.parametrize("action", ["reject", "withdraw"])
async def test_leaving_approved_keeps_the_tag_while_another_clip_is_approved(
    wired: Wired, db_engine: AsyncEngine, action: str
) -> None:
    """The tag is the mentee's, not the clip's: another approved clip of
    theirs, in another campaign, still earns it."""
    headers = await an_admin(db_engine)
    first = await an_invite(db_engine, status="approved")
    await an_invite(db_engine, status="approved", campaign="thank-you-2027", mentee_of=first)

    response = await wired.client.post(at(first, action), headers=headers)

    assert response.status_code == 200, response.text
    assert await tag_rows(db_engine) == []
    assert wired.audiences.calls == []


async def test_leaving_the_only_approved_clip_untags_though_another_is_not_approved(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    headers = await an_admin(db_engine)
    first = await an_invite(db_engine, status="approved")
    await an_invite(db_engine, status="rejected", campaign="thank-you-2027", mentee_of=first)

    response = await wired.client.post(at(first, "reject"), headers=headers)

    assert response.status_code == 200, response.text
    (tag,) = await tag_rows(db_engine)
    assert tag["payload"] == approved_tag(first, remove=True)
