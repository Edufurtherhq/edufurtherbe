"""Thank-you video doubles and rows, shared by every test that reaches the
video host or an invite (decision 372): the invite page and webhook, the admin
review, and the account purge.

Mux is the real adapter over an `httpx.MockTransport` (`mux_host`), signed as
in `test_video_host`; the marketing provider is `tests.emailit_fakes.FakeAudiences`.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.emailit_fakes import FakeAudiences
from tests.unit.helpers.video_host import KEY_ID, PRIVATE_KEY_B64, SECRET, TOKEN_ID, TOKEN_SECRET

from app.core.config import Settings
from app.infra.clients.video_host import MuxVideoHost
from conftest import add_user, build_api_app, client_for

APP = "https://app.example.test"


class Mux:
    """Mux's API: each direct upload gets the next id, counted, with what it
    was sent; each deletion is recorded, or refused while ``failing``."""

    def __init__(self) -> None:
        self.uploads = 0
        self.sent: list[dict[str, Any]] = []
        self.deleted: list[str] = []
        self.failing = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            if self.failing:
                return httpx.Response(503)
            self.deleted.append(request.url.path.rsplit("/", 1)[1])
            return httpx.Response(204)
        assert request.url.path.endswith("/uploads")
        self.uploads += 1
        self.sent.append(json.loads(request.content))
        return httpx.Response(
            201,
            json={
                "data": {
                    "id": f"upload-{self.uploads}",
                    "url": f"https://up.example/{self.uploads}",
                }
            },
        )


def mux_host(recorder: Mux) -> MuxVideoHost:
    """The real Mux adapter, answering through ``recorder``."""
    return MuxVideoHost(
        token_id=TOKEN_ID,
        token_secret=TOKEN_SECRET,
        webhook_secret=SECRET,
        signing_key_id=KEY_ID,
        signing_private_key=PRIVATE_KEY_B64,
        client=httpx.Client(transport=httpx.MockTransport(recorder)),
    )


@dataclass
class Wired:
    """The app with Mux and the marketing provider wired; import
    ``wired_fixture`` to use it as the ``wired`` fixture."""

    client: httpx.AsyncClient
    mux: Mux
    audiences: FakeAudiences
    app: Any


#: The campaign audience the wired app is configured with.
AUDIENCE_ID = "aud_thanks"


@pytest_asyncio.fixture(name="wired")
async def wired_fixture(db_engine: AsyncEngine) -> AsyncIterator[Wired]:
    settings = Settings(_env_file=None, app_base_url=APP, thank_you_audience_id=AUDIENCE_ID)
    app = build_api_app(db_engine, None, settings)
    recorder, audiences = Mux(), FakeAudiences()
    app.state.video_host = mux_host(recorder)
    app.state.audiences = audiences
    async with client_for(app) as client:
        yield Wired(client, recorder, audiences, app)


@dataclass
class Invite:
    id: UUID
    token: str
    mentee_email: str
    mentee_id: UUID
    mentor_id: UUID


async def an_invite(
    engine: AsyncEngine,
    *,
    status: str = "invited",
    expires_in: dt.timedelta = dt.timedelta(days=30),
    mentee_deleted: bool = False,
    campaign: str = "thank-you-2026",
    mentor_id: UUID | None = None,
    mentee_of: Invite | None = None,
) -> Invite:
    """An invite between a new mentee (or ``mentee_of``'s, in another
    ``campaign``) and a new mentor (or ``mentor_id``).
    Past ``invited`` it holds a consented clip: asset ``old-asset``, playback
    ``old-playback``, and a review time."""
    token = secrets.token_urlsafe(32)
    email = f"ty-{uuid4().hex[:8]}@example.test" if mentee_of is None else mentee_of.mentee_email
    async with engine.begin() as conn:
        mentee = (
            await add_user(conn, email, first_name="Amaka", last_name="Okafor")
            if mentee_of is None
            else mentee_of.mentee_id
        )
        mentor = mentor_id or await add_user(
            conn, f"m-{uuid4().hex[:8]}@example.test", first_name="Tunde", last_name="Bello"
        )
        extra = (
            ", consent_at = now(), consent_version = 'v0', video_provider = 'mux', "
            "video_upload_id = 'old-upload', video_asset_id = 'old-asset', "
            "video_playback_id = 'old-playback', duration_seconds = 42, reviewed_at = now()"
            if status != "invited"
            else ""
        )
        invite_id = (
            await conn.execute(
                text(
                    "INSERT INTO thank_you_video_invites "
                    "(campaign, mentee_id, mentor_id, token_hash, expires_at) "
                    "VALUES (:campaign, :mentee, :mentor, :digest, now() + :ttl) "
                    "RETURNING id"
                ),
                {
                    "campaign": campaign,
                    "mentee": mentee,
                    "mentor": mentor,
                    "ttl": expires_in,
                    "digest": hashlib.sha256(token.encode()).digest(),
                },
            )
        ).scalar_one()
        if extra:
            await conn.execute(
                text(f"UPDATE thank_you_video_invites SET status = :s{extra} WHERE id = :i"),  # noqa: S608
                {"s": status, "i": invite_id},
            )
        if mentee_deleted:
            await conn.execute(
                text("UPDATE users SET deleted_at = now() WHERE id = :u"), {"u": mentee}
            )
    return Invite(invite_id, token, email, mentee, mentor)


async def row(engine: AsyncEngine, invite_id: UUID) -> dict[str, Any]:
    async with engine.connect() as conn:
        found = await conn.execute(
            text("SELECT * FROM thank_you_video_invites WHERE id = :i"), {"i": invite_id}
        )
        return dict(found.mappings().one())
