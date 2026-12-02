"""Thank-you video invites: the link's page, its upload, and Mux's webhook
(decision 372).

The link's token is the only credential, so every link that opens nothing must
answer one `404` with one body; the webhook's signature is the only
authorization, so a forged ready event must change nothing. Mux is the real
adapter over an `httpx.MockTransport`, signed as in `test_video_host`; the
marketing provider is a recorder.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import secrets
import time
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.unit.test_video_host import (
    KEY_ID,
    PRIVATE_KEY_B64,
    SECRET,
    TOKEN_ID,
    TOKEN_SECRET,
    ready_body,
    sign,
)

from app.core.config import Settings
from app.core.errors import UpstreamError
from app.domain.enums import VideoProvider
from app.domain.thank_you_videos import (
    LENGTH_SLACK_SECONDS,
    MAX_CLIP_SECONDS,
    RECEIVED_TAG,
    UPLOADS_PER_INVITE,
)
from app.infra.clients.emailit_audiences import AudienceContact, AudienceOutcome
from app.infra.clients.video_host import MuxVideoHost
from app.infra.db.engine import create_session_factory
from app.infra.db.thank_you_video_store import find_open_invite, start_upload
from conftest import add_user, build_api_app, client_for

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

APP = "https://app.example.test"
WEBHOOK = "/api/v1/callbacks/mux"
CONSENT = {"consent": True, "consent_version": "2026-12-v1"}


def page(token: str) -> str:
    return f"/api/v1/thank-you-videos/invites/{token}"


def upload(token: str) -> str:
    return f"{page(token)}/upload"


@dataclass
class Audiences:
    """The marketing provider: records each tag, or raises while ``failing``."""

    tagged: list[tuple[str, list[str]]] = field(default_factory=list)
    failing: bool = False

    def upsert_contact(self, contact: AudienceContact) -> None:
        del contact

    def add_to_audience(self, email: str, audience_id: str) -> AudienceOutcome:
        del email, audience_id
        return AudienceOutcome.ADDED

    def add_tags(self, email: str, tags: Sequence[str]) -> None:
        if self.failing:
            raise UpstreamError("emailit answered 503")
        self.tagged.append((email, list(tags)))

    def delete_contact(self, email: str) -> None:
        del email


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


@dataclass
class Wired:
    client: httpx.AsyncClient
    mux: Mux
    audiences: Audiences
    app: Any


@pytest_asyncio.fixture
async def wired(db_engine: AsyncEngine) -> AsyncIterator[Wired]:
    app = build_api_app(db_engine, None, Settings(_env_file=None, app_base_url=APP))
    recorder, audiences = Mux(), Audiences()
    app.state.video_host = MuxVideoHost(
        token_id=TOKEN_ID,
        token_secret=TOKEN_SECRET,
        webhook_secret=SECRET,
        signing_key_id=KEY_ID,
        signing_private_key=PRIVATE_KEY_B64,
        client=httpx.Client(transport=httpx.MockTransport(recorder)),
    )
    app.state.audiences = audiences
    async with client_for(app) as client:
        yield Wired(client, recorder, audiences, app)


@dataclass
class Invite:
    id: UUID
    token: str
    mentee_email: str


async def an_invite(
    engine: AsyncEngine,
    *,
    status: str = "invited",
    expires_in: dt.timedelta = dt.timedelta(days=30),
    mentee_deleted: bool = False,
) -> Invite:
    token = secrets.token_urlsafe(32)
    email = f"ty-{uuid4().hex[:8]}@example.test"
    async with engine.begin() as conn:
        mentee = await add_user(conn, email, first_name="Amaka")
        mentor = await add_user(conn, f"m-{uuid4().hex[:8]}@example.test", first_name="Tunde")
        extra = (
            ", consent_at = now(), consent_version = 'v0', video_provider = 'mux', "
            "video_upload_id = 'old-upload', video_asset_id = 'old-asset', reviewed_at = now()"
            if status != "invited"
            else ""
        )
        invite_id = (
            await conn.execute(
                text(
                    "INSERT INTO thank_you_video_invites "
                    "(campaign, mentee_id, mentor_id, token_hash, expires_at) "
                    "VALUES ('thank-you-2026', :mentee, :mentor, :digest, now() + :ttl) "
                    "RETURNING id"
                ),
                {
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
    return Invite(invite_id, token, email)


async def row(engine: AsyncEngine, invite_id: UUID) -> dict[str, Any]:
    async with engine.connect() as conn:
        found = await conn.execute(
            text("SELECT * FROM thank_you_video_invites WHERE id = :i"), {"i": invite_id}
        )
        return dict(found.mappings().one())


def delivery(body: bytes) -> dict[str, str]:
    return {
        "Mux-Signature": sign(body, timestamp=int(time.time())),
        "Content-Type": "application/json",
    }


# --------------------------------------------------------------------------
# The page's read
# --------------------------------------------------------------------------


async def test_an_open_link_shows_both_first_names_and_the_clip_limit(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    invite = await an_invite(db_engine)

    answered = await wired.client.get(page(invite.token))

    assert answered.status_code == 200, answered.text
    assert answered.json() == {
        "mentee_first_name": "Amaka",
        "mentor_first_name": "Tunde",
        "status": "invited",
        "max_seconds": MAX_CLIP_SECONDS,
    }
    assert answered.headers["Cache-Control"] == "private, no-store"
    assert invite.token not in answered.text


async def test_every_link_that_opens_nothing_is_one_byte_identical_404(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    """**No enumeration**: wrong, malformed, too long, expired, withdrawn and
    a closed account all answer the same bytes, on the read and the upload."""
    expired = await an_invite(db_engine, expires_in=dt.timedelta(seconds=-1))
    withdrawn = await an_invite(db_engine, status="withdrawn")
    closed = await an_invite(db_engine, mentee_deleted=True)
    tokens = [
        secrets.token_urlsafe(32),
        "not a token!",
        "short",
        "a" * 129,
        expired.token,
        withdrawn.token,
        closed.token,
    ]

    reads = [await wired.client.get(page(token)) for token in tokens]
    uploads = [await wired.client.post(upload(token), json=CONSENT) for token in tokens]

    bodies = {answer.content for answer in reads + uploads}
    assert [answer.status_code for answer in reads + uploads] == [404] * (2 * len(tokens))
    assert len(bodies) == 1, bodies
    assert all(
        token not in answer.text for token, answer in zip(tokens * 2, reads + uploads, strict=True)
    )
    assert wired.mux.uploads == 0


# --------------------------------------------------------------------------
# The upload
# --------------------------------------------------------------------------


async def test_an_upload_records_consent_and_the_upload_and_returns_the_url(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    invite = await an_invite(db_engine)

    answered = await wired.client.post(upload(invite.token), json=CONSENT)

    assert answered.status_code == 200, answered.text
    assert answered.json() == {"upload_url": "https://up.example/1"}
    stored = await row(db_engine, invite.id)
    assert stored["consent_at"] is not None
    assert stored["consent_version"] == CONSENT["consent_version"]
    assert (stored["video_provider"], stored["video_upload_id"]) == ("mux", "upload-1")
    assert stored["status"] == "invited"


@pytest.mark.parametrize(
    "body",
    [
        {"consent": False, "consent_version": "v1"},
        {"consent": "true", "consent_version": "v1"},
        {"consent": 1, "consent_version": "v1"},
        {"consent_version": "v1"},
        {"consent": True},
        {"consent": True, "consent_version": ""},
        {"consent": True, "consent_version": "v1", "extra": 1},
    ],
)
async def test_an_upload_without_consent_literally_true_is_a_422_and_writes_nothing(
    wired: Wired, db_engine: AsyncEngine, body: dict[str, Any]
) -> None:
    invite = await an_invite(db_engine)

    answered = await wired.client.post(upload(invite.token), json=body)

    assert answered.status_code == 422, answered.text
    assert (await row(db_engine, invite.id))["consent_at"] is None
    assert wired.mux.uploads == 0


async def test_a_retry_keeps_the_first_consent_and_replaces_the_unfinished_upload(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    invite = await an_invite(db_engine)
    await wired.client.post(upload(invite.token), json=CONSENT)
    # Back-dated, as a retry a day later would find it: one test transaction
    # gives both requests the same `now()`.
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE thank_you_video_invites SET consent_at = consent_at - interval '1 day' "
                "WHERE id = :i"
            ),
            {"i": invite.id},
        )
    first = await row(db_engine, invite.id)

    again = await wired.client.post(
        upload(invite.token), json={"consent": True, "consent_version": "2027-v2"}
    )

    assert again.status_code == 200, again.text
    stored = await row(db_engine, invite.id)
    assert (stored["consent_at"], stored["consent_version"]) == (
        first["consent_at"],
        CONSENT["consent_version"],
    )
    assert stored["video_upload_id"] == "upload-2"


@pytest.mark.parametrize("status", ["uploaded", "approved", "rejected"])
async def test_an_invite_past_invited_is_a_409_and_keeps_its_clip(
    wired: Wired, db_engine: AsyncEngine, status: str
) -> None:
    invite = await an_invite(db_engine, status=status)

    answered = await wired.client.post(upload(invite.token), json=CONSENT)

    assert answered.status_code == 409, answered.text
    assert answered.json()["type"] == "/problems/video-already-received"
    stored = await row(db_engine, invite.id)
    assert (stored["status"], stored["video_upload_id"]) == (status, "old-upload")
    assert wired.mux.uploads == 0


async def test_past_the_rate_an_invite_gets_a_429_with_retry_after(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    invite = await an_invite(db_engine)
    other = await an_invite(db_engine)
    for _ in range(UPLOADS_PER_INVITE):
        assert (await wired.client.post(upload(invite.token), json=CONSENT)).status_code == 200

    refused = await wired.client.post(upload(invite.token), json=CONSENT)

    assert refused.status_code == 429, refused.text
    assert int(refused.headers["Retry-After"]) >= 1
    assert wired.mux.uploads == UPLOADS_PER_INVITE
    # Per invite: another link is unaffected.
    assert (await wired.client.post(upload(other.token), json=CONSENT)).status_code == 200


async def test_with_no_video_host_an_upload_is_a_503_and_writes_nothing(
    db_engine: AsyncEngine,
) -> None:
    invite = await an_invite(db_engine)
    app = build_api_app(db_engine, None, Settings(_env_file=None, app_base_url=APP))
    async with client_for(app) as client:
        answered = await client.post(upload(invite.token), json=CONSENT)

    assert answered.status_code == 503, answered.text
    assert answered.json()["type"] == "/problems/video-upload-unavailable"
    assert (await row(db_engine, invite.id))["consent_at"] is None


async def test_an_invite_closed_between_the_read_and_the_write_stores_nothing(
    db_engine: AsyncEngine,
) -> None:
    """The write is conditional: a clip recorded while the URL was being made
    is never overwritten by the upload that read the invite before it."""
    invite = await an_invite(db_engine)
    digest = hashlib.sha256(invite.token.encode()).digest()
    async with create_session_factory(db_engine)() as session:
        assert await find_open_invite(session, digest) is not None
        await session.execute(
            text(
                "UPDATE thank_you_video_invites SET status = 'uploaded', consent_at = now(), "
                "consent_version = 'v0', video_provider = 'mux', video_upload_id = 'won' "
                "WHERE id = :i"
            ),
            {"i": invite.id},
        )

        stored = await start_upload(
            session,
            digest,
            consent_version="v1",
            video_provider=VideoProvider.MUX,
            video_upload_id="late",
        )

        assert stored is False
        assert (await find_open_invite(session, digest)) is not None
        late = await session.execute(
            text("SELECT video_upload_id FROM thank_you_video_invites WHERE id = :i"),
            {"i": invite.id},
        )
        assert late.scalar_one() == "won"


# --------------------------------------------------------------------------
# The webhook
# --------------------------------------------------------------------------


async def uploaded(wired: Wired, engine: AsyncEngine) -> Invite:
    invite = await an_invite(engine)
    assert (await wired.client.post(upload(invite.token), json=CONSENT)).status_code == 200
    return invite


def ready(invite: Invite | None, upload_id: str, asset: str, **data: Any) -> bytes:
    """Mux's ``video.asset.ready``, labelled for ``invite`` (``None``: unlabelled)."""
    if invite is not None:
        data.setdefault("passthrough", f"ty-invite:{invite.id}")
    return ready_body(upload_id=upload_id, id=asset, **data)


def created(invite: Invite, upload_id: str, asset: str) -> bytes:
    """Mux's ``video.upload.asset_created`` for an upload made for ``invite``."""
    return json.dumps(
        {
            "type": "video.upload.asset_created",
            "data": {
                "id": upload_id,
                "asset_id": asset,
                "new_asset_settings": {"passthrough": f"ty-invite:{invite.id}"},
            },
        }
    ).encode()


async def send(wired: Wired, body: bytes) -> httpx.Response:
    return await wired.client.post(WEBHOOK, content=body, headers=delivery(body))


async def test_an_upload_is_labelled_with_its_invite_from_the_app_s_origin(
    db_engine: AsyncEngine,
) -> None:
    """The label is how every later event finds the invite; the origin is
    scheme, host and port only, whatever path the base URL has."""
    app = build_api_app(db_engine, None, Settings(_env_file=None, app_base_url=f"{APP}/en/start/"))
    recorder = Mux()
    app.state.video_host = MuxVideoHost(
        token_id=TOKEN_ID,
        token_secret=TOKEN_SECRET,
        webhook_secret=SECRET,
        signing_key_id=KEY_ID,
        signing_private_key=PRIVATE_KEY_B64,
        client=httpx.Client(transport=httpx.MockTransport(recorder)),
    )
    invite = await an_invite(db_engine)
    async with client_for(app) as client:
        assert (await client.post(upload(invite.token), json=CONSENT)).status_code == 200

    (sent,) = recorder.sent
    assert sent["cors_origin"] == APP
    assert sent["new_asset_settings"]["passthrough"] == f"ty-invite:{invite.id}"


async def test_a_ready_clip_marks_the_invite_uploaded_and_tags_the_mentee(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    invite = await uploaded(wired, db_engine)

    answered = await send(wired, ready(invite, "upload-1", "asset-9", duration=41.6))

    assert answered.status_code == 200, answered.text
    assert answered.json() == {"recorded": True}
    stored = await row(db_engine, invite.id)
    assert stored["status"] == "uploaded"
    assert (stored["video_asset_id"], stored["video_playback_id"]) == ("asset-9", "playback-1")
    assert stored["duration_seconds"] == 42
    assert wired.audiences.tagged == [(invite.mentee_email, [RECEIVED_TAG])]
    assert wired.mux.deleted == []


async def test_a_redelivered_ready_clip_changes_nothing(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    invite = await uploaded(wired, db_engine)
    body = ready(invite, "upload-1", "asset-9")
    await send(wired, body)
    before = await row(db_engine, invite.id)

    again = await send(wired, body)

    assert again.status_code == 200, again.text
    assert await row(db_engine, invite.id) == before
    assert wired.mux.deleted == []


async def test_a_failed_tag_is_a_5xx_and_the_redelivery_retries_only_the_tag(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    invite = await uploaded(wired, db_engine)
    body = ready(invite, "upload-1", "asset-9")
    wired.audiences.failing = True

    failed = await send(wired, body)

    assert failed.status_code == 502, failed.text
    recorded = await row(db_engine, invite.id)
    assert recorded["status"] == "uploaded"
    wired.audiences.failing = False

    retried = await send(wired, body)

    assert retried.status_code == 200, retried.text
    assert await row(db_engine, invite.id) == recorded
    assert wired.audiences.tagged == [(invite.mentee_email, [RECEIVED_TAG])]


async def test_a_superseded_upload_s_clip_is_deleted_and_the_retake_is_kept(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    """The mentee asked for a second URL, then the first upload finished too."""
    invite = await uploaded(wired, db_engine)
    assert (await wired.client.post(upload(invite.token), json=CONSENT)).status_code == 200

    stale = await send(wired, ready(invite, "upload-1", "asset-old"))

    assert stale.json() == {"recorded": False}
    assert wired.mux.deleted == ["asset-old"]
    stored = await row(db_engine, invite.id)
    assert (stored["status"], stored["video_upload_id"]) == ("invited", "upload-2")
    assert stored["video_asset_id"] is None
    assert wired.audiences.tagged == []

    kept = await send(wired, ready(invite, "upload-2", "asset-new"))

    assert kept.json() == {"recorded": True}
    stored = await row(db_engine, invite.id)
    assert (stored["status"], stored["video_asset_id"]) == ("uploaded", "asset-new")
    assert wired.mux.deleted == ["asset-old"]


async def test_a_retake_after_asset_created_leaves_no_asset_orphaned(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    invite = await uploaded(wired, db_engine)
    noted = await send(wired, created(invite, "upload-1", "asset-1"))
    assert noted.json() == {"recorded": True}
    assert (await row(db_engine, invite.id))["video_asset_id"] == "asset-1"
    assert (await wired.client.post(upload(invite.token), json=CONSENT)).status_code == 200
    assert (await row(db_engine, invite.id))["video_asset_id"] is None

    # The first upload's asset is unwanted at whichever event names it next.
    await send(wired, created(invite, "upload-1", "asset-1"))
    await send(wired, ready(invite, "upload-1", "asset-1"))
    await send(wired, ready(invite, "upload-2", "asset-2"))

    assert set(wired.mux.deleted) == {"asset-1"}
    stored = await row(db_engine, invite.id)
    assert (stored["status"], stored["video_asset_id"]) == ("uploaded", "asset-2")


async def test_the_newest_clip_of_the_upload_wins_and_the_noted_one_is_deleted(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    """An asset noted at creation that is not the one that becomes ready is
    left at the host by nothing: it is deleted when the other is recorded."""
    invite = await uploaded(wired, db_engine)
    await send(wired, created(invite, "upload-1", "asset-1"))

    answered = await send(wired, ready(invite, "upload-1", "asset-2"))

    assert answered.json() == {"recorded": True}
    stored = await row(db_engine, invite.id)
    assert (stored["status"], stored["video_asset_id"]) == ("uploaded", "asset-2")
    assert wired.mux.deleted == ["asset-1"]


async def test_a_clip_after_the_recorded_one_is_deleted(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    invite = await uploaded(wired, db_engine)
    await send(wired, ready(invite, "upload-1", "asset-9"))

    answered = await send(wired, ready(invite, "upload-1", "asset-10"))

    assert answered.json() == {"recorded": False}
    assert (await row(db_engine, invite.id))["video_asset_id"] == "asset-9"
    assert wired.mux.deleted == ["asset-10"]
    assert len(wired.audiences.tagged) == 1


async def test_a_withdrawn_invite_s_clip_is_deleted_and_not_tagged(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    invite = await an_invite(db_engine, status="withdrawn")

    answered = await send(wired, ready(invite, "old-upload", "asset-9"))

    assert answered.json() == {"recorded": False}
    stored = await row(db_engine, invite.id)
    assert (stored["status"], stored["video_asset_id"]) == ("withdrawn", "old-asset")
    assert wired.mux.deleted == ["asset-9"]
    assert wired.audiences.tagged == []


@pytest.mark.parametrize(
    "label",
    ["ty-invite:not-a-uuid", f"ty-invite:{uuid4()}"],
    # Stable ids: a random one makes xdist workers collect different tests.
    ids=["unparseable-id", "unknown-invite"],
)
async def test_a_labelled_clip_no_invite_holds_is_deleted(wired: Wired, label: str) -> None:
    answered = await send(wired, ready(None, "upload-1", "asset-9", passthrough=label))

    assert answered.status_code == 200, answered.text
    assert answered.json() == {"recorded": False}
    assert wired.mux.deleted == ["asset-9"]


@pytest.mark.parametrize("label", [None, "team-video-2026"])
async def test_an_asset_nobody_here_labelled_is_never_touched(
    wired: Wired, db_engine: AsyncEngine, label: str | None
) -> None:
    """The team's own videos share the Mux environment."""
    invite = await uploaded(wired, db_engine)
    before = await row(db_engine, invite.id)
    labelled = {"passthrough": label} if label else {}

    answered = await send(wired, ready(None, "upload-1", "asset-team", **labelled))

    assert answered.status_code == 200, answered.text
    assert answered.json() == {"recorded": False}
    assert wired.mux.deleted == []
    assert await row(db_engine, invite.id) == before


async def test_a_clip_longer_than_asked_is_deleted_and_the_invite_stays_open(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    invite = await uploaded(wired, db_engine)
    over = MAX_CLIP_SECONDS + LENGTH_SLACK_SECONDS + 1

    answered = await send(wired, ready(invite, "upload-1", "asset-9", duration=over))

    assert answered.json() == {"recorded": False}
    stored = await row(db_engine, invite.id)
    assert (stored["status"], stored["video_asset_id"]) == ("invited", None)
    assert wired.mux.deleted == ["asset-9"]
    assert wired.audiences.tagged == []
    # Within the slack is kept.
    assert (await wired.client.post(upload(invite.token), json=CONSENT)).status_code == 200
    near = MAX_CLIP_SECONDS + LENGTH_SLACK_SECONDS
    kept = await send(wired, ready(invite, "upload-2", "asset-10", duration=near))
    assert kept.json() == {"recorded": True}


async def test_a_failed_deletion_is_a_5xx_and_the_redelivery_deletes_again(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    invite = await an_invite(db_engine, status="withdrawn")
    body = ready(invite, "old-upload", "asset-9")
    wired.mux.failing = True

    assert (await send(wired, body)).status_code == 502
    wired.mux.failing = False

    assert (await send(wired, body)).status_code == 200
    assert wired.mux.deleted == ["asset-9"]


@pytest.mark.parametrize("forgery", ["unsigned", "wrong secret", "body altered", "stale"])
async def test_a_delivery_that_is_not_mux_s_is_a_401_and_changes_nothing(
    wired: Wired, db_engine: AsyncEngine, forgery: str
) -> None:
    invite = await uploaded(wired, db_engine)
    body = ready(invite, "upload-1", "asset-9")
    headers = delivery(body)
    if forgery == "unsigned":
        del headers["Mux-Signature"]
    if forgery == "wrong secret":
        headers["Mux-Signature"] = sign(body, secret="not ours", timestamp=int(time.time()))  # noqa: S106
    if forgery == "body altered":
        body = body.replace(b"asset-9", b"asset-6")
    if forgery == "stale":
        headers["Mux-Signature"] = sign(body, timestamp=int(time.time()) - 3600)

    answered = await wired.client.post(WEBHOOK, content=body, headers=headers)

    assert answered.status_code == 401, answered.text
    assert (await row(db_engine, invite.id))["status"] == "invited"
    assert wired.audiences.tagged == []


async def test_with_no_video_host_every_delivery_is_refused(db_engine: AsyncEngine) -> None:
    body = ready_body(upload_id="upload-1", id="asset-9")
    app = build_api_app(db_engine, None, Settings(_env_file=None))
    async with client_for(app) as client:
        answered = await client.post(WEBHOOK, content=body, headers=delivery(body))

    assert answered.status_code == 401, answered.text


# --------------------------------------------------------------------------
# What the logs never hold
# --------------------------------------------------------------------------


async def test_no_log_line_holds_the_token_or_the_address(
    wired: Wired, db_engine: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    invite = await an_invite(db_engine)
    wired.audiences.failing = True
    body = ready(invite, "upload-1", "asset-9")

    with caplog.at_level(logging.DEBUG):
        await wired.client.get(page(invite.token))
        await wired.client.post(upload(invite.token), json=CONSENT)
        await wired.client.post(WEBHOOK, content=body, headers=delivery(body))

    # The server's own records: the test client's httpx lines are not the app's.
    logged = " ".join(
        str(record.__dict__) for record in caplog.records if record.name.startswith("app.")
    )
    assert "thank-you upload started" in logged
    assert "thank-you video tag failed" in logged
    for secret in (invite.token, invite.mentee_email, SECRET, "https://up.example/"):
        assert secret not in logged
