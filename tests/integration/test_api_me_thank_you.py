"""A mentor's thank-you reveal, `GET /me/thank-you` (decision 373).

Behind `THANK_YOU_REVEAL_ENABLED` and the team video: off, not ready, or a
caller who never delivered a session, the route answers as if it did not
exist. Otherwise the team video and the caller's own approved clips, each with
a playback token signed by the real Mux adapter (`wired`, decision 372's).
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import add_session, token_for
from tests.integration.helpers.api_preview_sessions import an_admin, start
from tests.integration.helpers.api_preview_swap import assert_read_only, blocked, previewing
from tests.integration.thank_you_fakes import (  # noqa: F401 - wired_fixture is a fixture
    Wired,
    an_invite,
    wired_fixture,
)
from tests.unit.helpers.video_host import PUBLIC_PEM

from app.api.deps.core import NO_SUCH_ENDPOINT
from app.domain.thank_you_reveal import (
    REVEAL_CAMPAIGN,
    REVEAL_NOTICE_KEY,
    REVEAL_PLAYBACK_LIFETIME,
)
from app.infra.clients.video_host import NullVideoHost
from conftest import PROBLEM_JSON, add_user, bearer

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

ROUTE = "/api/v1/me/thank-you"
TEAM = "team-playback-1"


def switched(app: Any, **values: Any) -> None:
    """Run ``app`` on its settings with ``values`` changed."""
    app.state.settings = app.state.settings.model_copy(update=values)


@pytest_asyncio.fixture
async def reveal(wired: Wired) -> AsyncIterator[Wired]:
    """`wired` with the reveal on and the team video set."""
    switched(wired.app, thank_you_reveal_enabled=True, thank_you_team_playback_id=TEAM)
    yield wired


async def a_mentor(engine: AsyncEngine, *, delivered: bool = True) -> tuple[UUID, dict[str, str]]:
    """A mentor and their bearer header; ``delivered``: one completed session."""
    async with engine.begin() as conn:
        mentor = await add_user(
            conn, f"tym-{uuid4().hex[:8]}@example.test", first_name="Tunde", primary_role="mentor"
        )
    if delivered:
        await add_session(engine, mentor)
    return mentor, bearer(await token_for(engine, mentor))


async def a_clip(
    engine: AsyncEngine,
    mentor: UUID,
    playback: str | None,
    *,
    status: str = "approved",
    reviewed_days_ago: int = 1,
    last_name: str | None = "Okafor",
    campaign: str = REVEAL_CAMPAIGN,
    mentee_deleted: bool = False,
) -> UUID:
    """An invite for ``mentor`` holding clip ``playback``, by mentee Amaka."""
    invite = await an_invite(engine, status=status, mentee_deleted=mentee_deleted)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE thank_you_video_invites SET mentor_id = :m, campaign = :c, "
                "video_provider = 'mux', video_playback_id = :p, duration_seconds = 42, "
                "reviewed_at = now() - make_interval(days => :d) WHERE id = :i"
            ),
            {"m": mentor, "c": campaign, "p": playback, "d": reviewed_days_ago, "i": invite.id},
        )
        await conn.execute(
            text(
                "UPDATE users SET last_name = :l WHERE id = "
                "(SELECT mentee_id FROM thank_you_video_invites WHERE id = :i)"
            ),
            {"l": last_name, "i": invite.id},
        )
    return invite.id


def played(token: str) -> dict[str, Any]:
    """The claims of a playback token, verified against the signing key."""
    claims: dict[str, Any] = jwt.decode(token, PUBLIC_PEM, algorithms=["RS256"], audience="v")
    return claims


# --------------------------------------------------------------------------
# Not there: off, not ready, not eligible
# --------------------------------------------------------------------------


def assert_absent(answer: httpx.Response) -> None:
    assert answer.status_code == 404, answer.text
    assert answer.headers["content-type"].startswith(PROBLEM_JSON)
    assert answer.json()["detail"] == NO_SUCH_ENDPOINT


async def test_switched_off_it_is_404_for_everyone_before_the_token_is_read(
    wired: Wired,
    db_engine: AsyncEngine,
) -> None:
    switched(wired.app, thank_you_team_playback_id=TEAM)
    mentor, headers = await a_mentor(db_engine)
    await a_clip(db_engine, mentor, "pb-1")

    anonymous = await wired.client.get(ROUTE)
    eligible = await wired.client.get(ROUTE, headers=headers)

    assert_absent(anonymous)
    assert_absent(eligible)
    assert anonymous.content == eligible.content


async def test_on_with_no_host_to_sign_it_is_the_same_404(
    reveal: Wired, db_engine: AsyncEngine
) -> None:
    """Nothing could play, so nothing is there."""
    reveal.app.state.video_host = NullVideoHost()
    mentor, headers = await a_mentor(db_engine)
    await a_clip(db_engine, mentor, "pb-1")

    assert_absent(await reveal.client.get(ROUTE))
    assert_absent(await reveal.client.get(ROUTE, headers=headers))


async def test_with_no_team_video_a_mentor_gets_their_clips_alone(
    reveal: Wired, db_engine: AsyncEngine
) -> None:
    """The team video is optional (owner, 2026-12-20): the clips still play."""
    switched(reveal.app, thank_you_team_playback_id=None)
    mentor, headers = await a_mentor(db_engine)
    await a_clip(db_engine, mentor, "pb-1")

    answer = await reveal.client.get(ROUTE, headers=headers)

    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["team_video"] is None
    assert [clip["playback_id"] for clip in body["clips"]] == ["pb-1"]
    assert played(body["clips"][0]["playback_token"])["sub"] == "pb-1"


async def test_with_no_team_video_and_no_clip_there_is_nothing_so_404(
    reveal: Wired, db_engine: AsyncEngine
) -> None:
    switched(reveal.app, thank_you_team_playback_id=None)
    _, headers = await a_mentor(db_engine)

    assert_absent(await reveal.client.get(ROUTE, headers=headers))


async def test_on_and_ready_an_anonymous_caller_is_asked_to_sign_in(reveal: Wired) -> None:
    assert (await reveal.client.get(ROUTE)).status_code == 401


@pytest.mark.parametrize(
    "status", ["confirmed", "cancelled", "no_show"], ids=["confirmed", "cancelled", "no-show"]
)
async def test_a_mentor_who_never_completed_a_session_gets_the_same_404(
    reveal: Wired, db_engine: AsyncEngine, status: str
) -> None:
    mentor, headers = await a_mentor(db_engine, delivered=False)
    await add_session(db_engine, mentor, status=status)
    await a_clip(db_engine, mentor, "pb-1")
    switched_off = reveal.app.state.settings.model_copy(update={"thank_you_reveal_enabled": False})

    answer = await reveal.client.get(ROUTE, headers=headers)
    reveal.app.state.settings = switched_off
    off = await reveal.client.get(ROUTE, headers=headers)

    assert_absent(answer)
    assert answer.content == off.content


async def test_completing_sessions_as_a_mentee_does_not_count(
    reveal: Wired, db_engine: AsyncEngine
) -> None:
    """Delivered means as the mentor: a mentor's own completed sessions as
    somebody's mentee are not sessions they gave."""
    someone, _ = await a_mentor(db_engine, delivered=False)
    caller, headers = await a_mentor(db_engine, delivered=False)
    await add_session(db_engine, someone, mentee=caller)

    assert_absent(await reveal.client.get(ROUTE, headers=headers))


# --------------------------------------------------------------------------
# The reveal
# --------------------------------------------------------------------------


async def test_an_eligible_mentor_gets_the_team_video_and_only_their_approved_clips_by_approval(
    reveal: Wired, db_engine: AsyncEngine
) -> None:
    mentor, headers = await a_mentor(db_engine)
    other, _ = await a_mentor(db_engine)
    await a_clip(db_engine, mentor, "pb-newer", reviewed_days_ago=1)
    await a_clip(db_engine, mentor, "pb-older", reviewed_days_ago=3, last_name=None)
    # None of these reaches the caller.
    await a_clip(db_engine, other, "pb-other-mentor")
    for status in ("invited", "uploaded", "rejected", "withdrawn"):
        await a_clip(db_engine, mentor, f"pb-{status}", status=status)
    await a_clip(db_engine, mentor, "pb-deleted-mentee", mentee_deleted=True)
    await a_clip(db_engine, mentor, "pb-last-year", campaign="thank-you-2025")
    await a_clip(db_engine, mentor, None)  # approved, but the host never said it is ready

    answer = await reveal.client.get(ROUTE, headers=headers)

    assert answer.status_code == 200, answer.text
    body = answer.json()
    tokens = [body["team_video"].pop("playback_token")] + [
        clip.pop("playback_token") for clip in body["clips"]
    ]
    assert body == {
        "notice_key": REVEAL_NOTICE_KEY,
        "seen": False,
        "team_video": {"playback_id": TEAM},
        "clips": [
            {
                "playback_id": "pb-older",
                "mentee_first_name": "Amaka",
                "mentee_last_initial": None,
                "duration_seconds": 42,
            },
            {
                "playback_id": "pb-newer",
                "mentee_first_name": "Amaka",
                "mentee_last_initial": "O",
                "duration_seconds": 42,
            },
        ],
    }
    assert [played(token)["sub"] for token in tokens] == [TEAM, "pb-older", "pb-newer"]
    assert answer.headers["Cache-Control"] == "private, no-store"


async def test_another_eligible_mentor_sees_only_their_own_clip(
    reveal: Wired, db_engine: AsyncEngine
) -> None:
    mentor, _ = await a_mentor(db_engine)
    other, headers = await a_mentor(db_engine)
    await a_clip(db_engine, mentor, "pb-mine")
    await a_clip(db_engine, other, "pb-theirs")

    clips = (await reveal.client.get(ROUTE, headers=headers)).json()["clips"]

    assert [clip["playback_id"] for clip in clips] == ["pb-theirs"]


async def test_an_eligible_mentor_with_no_clip_still_gets_the_team_video(
    reveal: Wired, db_engine: AsyncEngine
) -> None:
    _, headers = await a_mentor(db_engine)

    answer = await reveal.client.get(ROUTE, headers=headers)

    assert answer.status_code == 200, answer.text
    assert answer.json()["clips"] == []
    assert played(answer.json()["team_video"]["playback_token"])["sub"] == TEAM


async def test_each_token_plays_its_own_video_for_two_hours(
    reveal: Wired, db_engine: AsyncEngine
) -> None:
    mentor, headers = await a_mentor(db_engine)
    await a_clip(db_engine, mentor, "pb-1")
    before = time.time()

    body = (await reveal.client.get(ROUTE, headers=headers)).json()

    lifetime = REVEAL_PLAYBACK_LIFETIME.total_seconds()
    for video in (body["team_video"], body["clips"][0]):
        claims = played(video["playback_token"])
        assert claims["sub"] == video["playback_id"]
        assert before + lifetime - 1 <= claims["exp"] <= time.time() + lifetime + 1


async def test_seen_follows_the_callers_own_notice(reveal: Wired, db_engine: AsyncEngine) -> None:
    """The player opens once: closed under `notice_key`, it stays closed, for
    this mentor only."""
    _, headers = await a_mentor(db_engine)
    _, other = await a_mentor(db_engine)

    before = (await reveal.client.get(ROUTE, headers=headers)).json()
    closed = await reveal.client.put(
        f"/api/v1/me/seen-items/{before['notice_key']}", headers=headers
    )
    after = (await reveal.client.get(ROUTE, headers=headers)).json()
    theirs = (await reveal.client.get(ROUTE, headers=other)).json()

    assert closed.status_code == 204, closed.text
    assert (before["seen"], after["seen"], theirs["seen"]) == (False, True, False)


async def test_the_body_names_nobody_beyond_the_player(
    reveal: Wired, db_engine: AsyncEngine
) -> None:
    mentor, headers = await a_mentor(db_engine)
    invite = await a_clip(db_engine, mentor, "pb-1")
    async with db_engine.connect() as conn:
        mentee, email = (
            await conn.execute(
                text(
                    "SELECT u.id, u.email FROM thank_you_video_invites i "
                    "JOIN users u ON u.id = i.mentee_id WHERE i.id = :i"
                ),
                {"i": invite},
            )
        ).one()

    answer = (await reveal.client.get(ROUTE, headers=headers)).text

    for leaked in (str(invite), str(mentee), str(mentor), email, "Okafor", "old-asset"):
        assert leaked not in answer


@pytest.mark.isolated_db
async def test_an_admin_previewing_the_mentor_is_refused_and_the_mentor_is_not(
    reveal: Wired, db_engine: AsyncEngine
) -> None:
    """Refused in a preview (decision 313), as push and calendar are: the
    mentees consented to the mentor seeing their clips, not to an admin."""
    switched(reveal.app, preview_as_user_enabled=True)
    mentor, headers = await a_mentor(db_engine)
    await a_clip(db_engine, mentor, "pb-1")
    admin = await an_admin(db_engine)
    preview = (await start(reveal.client, admin, mentor))["id"]

    refused = await reveal.client.get(ROUTE, headers=previewing(admin, preview))
    own = await reveal.client.get(ROUTE, headers=headers)

    assert_read_only(refused)
    assert "pb-1" not in refused.text
    assert await blocked(db_engine, preview) == [("GET", ROUTE)]
    assert own.status_code == 200, own.text
    assert [clip["playback_id"] for clip in own.json()["clips"]] == ["pb-1"]
