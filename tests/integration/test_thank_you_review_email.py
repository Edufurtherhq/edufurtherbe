"""Staff are emailed when a thank-you clip is ready to review (decision 372).

**What carries weight**: only the admins `THANK_YOU_REVIEW_EMAILS` names, and
only while their grant is live, are queued; a blank setting queues nobody; a
redelivered webhook queues nothing more; a clip whose mentee or mentor left
queues nothing; and the email names both people, the
clip's length and the review page, read when it is sent.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from tests.emailit_fakes import FakeAudiences
from tests.integration.helpers.api_application_alert import grant
from tests.integration.helpers.api_notifications import Recorder
from tests.integration.helpers.api_thank_you_videos import CONSENT, ready, send, upload
from tests.integration.thank_you_fakes import APP, Mux, Wired, an_invite, mux_host

from app.core.config import Settings
from app.domain.messages import build_variables
from app.domain.notifications import Notification
from app.infra.db.outbox import drain
from conftest import add_user, build_api_app, client_for

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

REVIEWER = "reviewer@example.com"
OTHER_ADMIN = "other-admin@example.com"
NOT_AN_ADMIN = "marketing@example.com"
REVOKED = "revoked@example.com"


async def wired_with(engine: AsyncEngine, emails: list[str]) -> AsyncIterator[Wired]:
    settings = Settings(_env_file=None, app_base_url=APP, thank_you_review_emails=emails)
    app = build_api_app(engine, None, settings)
    recorder, audiences = Mux(), FakeAudiences()
    app.state.video_host = mux_host(recorder)
    app.state.audiences = audiences
    async with client_for(app) as client:
        yield Wired(client, recorder, audiences, app)


@pytest_asyncio.fixture(name="staff")
async def staff_fixture(db_engine: AsyncEngine) -> dict[str, UUID]:
    """Three admins and one plain user, keyed by address."""
    people: dict[str, UUID] = {}
    for email, role in (
        (REVIEWER, "limited_access"),
        (OTHER_ADMIN, "super_admin"),
        (REVOKED, "limited_access"),
        (NOT_AN_ADMIN, None),
    ):
        async with db_engine.begin() as conn:
            people[email] = await add_user(conn, email, first_name="Sam")
        if role:
            await grant(db_engine, people[email], role, revoked=email == REVOKED)
    return people


async def queued_for(engine: AsyncEngine, invite_id: UUID) -> list[str]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT payload ->> 'recipient_id' FROM outbox_events "
                "WHERE event_type = :e AND entity_id = :i ORDER BY id"
            ),
            {"e": Notification.THANK_YOU_VIDEO_RECEIVED.value, "i": invite_id},
        )
        return [str(found) for found in rows.scalars().all()]


async def clip_in(wired: Wired, engine: AsyncEngine, **data: Any) -> Any:
    invite = await an_invite(engine)
    assert (await wired.client.post(upload(invite.token), json=CONSENT)).status_code == 200
    body = ready(invite, "upload-1", "asset-9", **data)
    assert (await send(wired, body)).status_code == 200
    return invite, body


async def test_only_the_listed_live_admins_are_emailed_once(
    db_engine: AsyncEngine, staff: dict[str, UUID]
) -> None:
    listed = [REVIEWER.upper(), NOT_AN_ADMIN, REVOKED]
    async for wired in wired_with(db_engine, listed):
        invite, body = await clip_in(wired, db_engine, duration=61.6)

        assert await queued_for(db_engine, invite.id) == [str(staff[REVIEWER])]

        assert (await send(wired, body)).status_code == 200
        assert await queued_for(db_engine, invite.id) == [str(staff[REVIEWER])]


async def test_a_blank_setting_emails_nobody(
    db_engine: AsyncEngine, staff: dict[str, UUID]
) -> None:
    del staff
    async for wired in wired_with(db_engine, []):
        invite, _ = await clip_in(wired, db_engine)

        assert await queued_for(db_engine, invite.id) == []


async def test_a_refused_clip_emails_nobody(db_engine: AsyncEngine, staff: dict[str, UUID]) -> None:
    del staff
    async for wired in wired_with(db_engine, [REVIEWER]):
        invite, _ = await clip_in(wired, db_engine, duration=10_000)

        assert await queued_for(db_engine, invite.id) == []


@pytest.mark.parametrize("closed", ["mentee", "mentor"])
async def test_a_clip_whose_person_left_emails_nobody(
    db_engine: AsyncEngine, staff: dict[str, UUID], closed: str
) -> None:
    """The review link would open nothing: a reviewer never sees a closed
    account's clip."""
    del staff
    async for wired in wired_with(db_engine, [REVIEWER]):
        invite = await an_invite(db_engine)
        assert (await wired.client.post(upload(invite.token), json=CONSENT)).status_code == 200
        async with db_engine.begin() as conn:
            await conn.execute(
                text("UPDATE users SET deleted_at = now() WHERE id = :u"),
                {"u": invite.mentee_id if closed == "mentee" else invite.mentor_id},
            )

        assert (await send(wired, ready(invite, "upload-1", "asset-9"))).status_code == 200

        assert await queued_for(db_engine, invite.id) == []


async def test_the_email_names_both_people_the_length_and_the_review_page(
    db_engine: AsyncEngine, staff: dict[str, UUID]
) -> None:
    del staff
    async for wired in wired_with(db_engine, [REVIEWER]):
        invite, _ = await clip_in(wired, db_engine, duration=61.6)
    recorder = Recorder()

    async with async_sessionmaker(db_engine, expire_on_commit=False)() as session:
        await drain(
            session,
            notifier=recorder,
            now=dt.datetime.now(dt.UTC),
            settings=Settings(_env_file=None, app_base_url=APP),
        )
        await session.commit()

    (message,) = [
        m for m in recorder.sent if m["notification"] == Notification.THANK_YOU_VIDEO_RECEIVED
    ]
    assert message["to"] == REVIEWER
    variables = build_variables(
        ["menteeName", "mentorName", "clipLength", "reviewUrl"], message["context"]
    )
    assert variables["menteeName"] == "Amaka Okafor"
    assert variables["mentorName"] == "Tunde Bello"
    assert variables["clipLength"] == "1:02"
    assert variables["reviewUrl"].startswith(f"{APP}/admin/thank-you-videos/{invite.id}")
