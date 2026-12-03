"""Emailit contact tags in the outbox (decision 372): queued with the fact that
earns them, added by `drain_emailit_tags`, retried by the hourly sweep.

**A missing contact is final, not retried**: nothing at Emailit can stop
reminding a contact it does not hold, so the row is `skipped`, never `failed`.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from tests.emailit_fakes import FakeAudiences
from tests.integration.thank_you_fakes import Invite, an_invite

from app.core.config import Settings
from app.domain.notifications import Channel
from app.domain.thank_you_videos import RECEIVED_TAG
from app.infra.clients.emailit import EmailitError
from app.infra.db.outbox import (
    MAX_ATTEMPTS,
    NO_CONTACT,
    THANK_YOU_INVITE,
    deliver,
    drain_emailit_tags,
    enqueue_tag,
)
from app.infra.jobs import runner
from app.infra.jobs.runner import RuntimeJobs

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

AT = dt.datetime(2026, 12, 3, 10, 0, tzinfo=dt.UTC)


async def queued(engine: AsyncEngine) -> Invite:
    """An invite whose mentee is owed the received tag."""
    invite = await an_invite(engine)
    async with async_sessionmaker(engine)() as session:
        await enqueue_tag(
            session,
            entity_type=THANK_YOU_INVITE,
            entity_id=invite.id,
            recipient_id=invite.mentee_id,
            tag=RECEIVED_TAG,
        )
        await session.commit()
    return invite


async def tag_rows(engine: AsyncEngine) -> list[dict[str, Any]]:
    async with engine.connect() as conn:
        found = await conn.execute(
            text(
                "SELECT event_type, entity_type, entity_id, destination, payload, status, "
                "attempts, error_detail FROM outbox_events WHERE destination = :d"
            ),
            {"d": Channel.EMAILIT_TAG.value},
        )
        return [dict(row) for row in found.mappings()]


async def drained(engine: AsyncEngine, audiences: FakeAudiences) -> dict[str, int]:
    async with async_sessionmaker(engine)() as session:
        counts = await drain_emailit_tags(session, audiences=audiences, now=AT)
        await session.commit()
    return counts


async def test_a_tag_is_queued_for_the_recipient_not_their_address(
    db_engine: AsyncEngine,
) -> None:
    invite = await queued(db_engine)

    (row,) = await tag_rows(db_engine)
    assert (row["entity_type"], row["entity_id"], row["status"]) == (
        THANK_YOU_INVITE,
        invite.id,
        "pending",
    )
    assert row["payload"] == {"recipient_id": str(invite.mentee_id), "tag": RECEIVED_TAG}
    assert invite.mentee_email not in str(row)


async def test_the_drain_adds_the_tag_once_at_the_recipient_s_address(
    db_engine: AsyncEngine,
) -> None:
    invite = await queued(db_engine)
    audiences = FakeAudiences()

    first = await drained(db_engine, audiences)
    second = await drained(db_engine, audiences)

    assert first == {"sent": 1, "skipped": 0, "failed": 0}
    assert second == {"sent": 0, "skipped": 0, "failed": 0}
    assert audiences.tags == [(invite.mentee_email, (RECEIVED_TAG,))]
    (row,) = await tag_rows(db_engine)
    assert (row["status"], row["attempts"]) == ("sent", 1)


async def test_a_refused_tag_stays_pending_for_the_next_sweep(db_engine: AsyncEngine) -> None:
    invite = await queued(db_engine)
    down = FakeAudiences(fail_all=True)

    counts = await drained(db_engine, down)

    assert counts == {"sent": 0, "skipped": 0, "failed": 1}
    (row,) = await tag_rows(db_engine)
    assert (row["status"], row["attempts"]) == ("pending", 1)
    up = FakeAudiences()
    await drained(db_engine, up)
    assert up.tags == [(invite.mentee_email, (RECEIVED_TAG,))]


async def test_a_tag_refused_every_time_stops_at_the_bound(db_engine: AsyncEngine) -> None:
    await queued(db_engine)
    down = FakeAudiences(fail_all=True)

    for _ in range(MAX_ATTEMPTS + 1):
        await drained(db_engine, down)

    assert down.calls == ["add_tags"] * MAX_ATTEMPTS
    (row,) = await tag_rows(db_engine)
    assert (row["status"], row["attempts"]) == ("failed", MAX_ATTEMPTS)


async def test_no_contact_at_emailit_is_skipped_and_never_retried(db_engine: AsyncEngine) -> None:
    await queued(db_engine)
    missing = FakeAudiences(
        fail_all=True, error=EmailitError("emailit POST failed with 404", status=404)
    )

    first = await drained(db_engine, missing)
    await drained(db_engine, missing)

    assert first == {"sent": 0, "skipped": 1, "failed": 0}
    assert missing.calls == ["add_tags"]
    (row,) = await tag_rows(db_engine)
    assert (row["status"], row["attempts"], row["error_detail"]) == ("skipped", 1, NO_CONTACT)


async def test_a_recipient_no_longer_live_is_skipped_without_a_call(
    db_engine: AsyncEngine,
) -> None:
    invite = await queued(db_engine)
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE users SET deleted_at = now() WHERE id = :u"), {"u": invite.mentee_id}
        )
    audiences = FakeAudiences()

    counts = await drained(db_engine, audiences)

    assert counts == {"sent": 0, "skipped": 1, "failed": 0}
    assert audiences.calls == []
    (row,) = await tag_rows(db_engine)
    assert (row["status"], row["error_detail"]) == ("skipped", "no address")


async def test_a_request_adds_only_the_tags_it_queued(db_engine: AsyncEngine) -> None:
    """Sent right after the response (`deliver`): another pending tag is the
    sweep's, never the request's."""
    mine, other = await queued(db_engine), await queued(db_engine)
    async with db_engine.connect() as conn:
        mine_id = (
            await conn.execute(
                text("SELECT id FROM outbox_events WHERE entity_id = :e"), {"e": mine.id}
            )
        ).scalar_one()
    audiences = FakeAudiences()

    await deliver(
        async_sessionmaker(db_engine),
        notifier=None,
        web_push=None,
        settings=Settings(_env_file=None),
        ids=[mine_id],
        audiences=audiences,
    )

    assert audiences.tags == [(mine.mentee_email, (RECEIVED_TAG,))]
    statuses = {row["entity_id"]: row["status"] for row in await tag_rows(db_engine)}
    assert statuses == {mine.id: "sent", other.id: "pending"}


@pytest.mark.parametrize("dry_run", [False, True])
async def test_the_hourly_sweep_adds_queued_tags(
    db_engine: AsyncEngine,
    migrated_database: str,
    monkeypatch: pytest.MonkeyPatch,
    dry_run: bool,
) -> None:
    invite = await queued(db_engine)
    audiences = FakeAudiences()
    monkeypatch.setattr(runner, "audiences_for", lambda _settings: audiences)

    result = await RuntimeJobs(
        Settings(_env_file=None, database_url=SecretStr(migrated_database))  # type: ignore[call-arg]
    ).run("settle-sessions", dry_run=dry_run)

    assert result.counts["tags_sent"] == (0 if dry_run else 1)
    assert audiences.tags == ([] if dry_run else [(invite.mentee_email, (RECEIVED_TAG,))])
    (row,) = await tag_rows(db_engine)
    assert row["status"] == ("pending" if dry_run else "sent")


async def test_with_emailit_off_the_hourly_sweep_leaves_tags_waiting(
    db_engine: AsyncEngine, migrated_database: str
) -> None:
    await queued(db_engine)

    result = await RuntimeJobs(
        Settings(_env_file=None, database_url=SecretStr(migrated_database))  # type: ignore[call-arg]
    ).run("settle-sessions", dry_run=False)

    assert result.counts["tags_sent"] == 0
    (row,) = await tag_rows(db_engine)
    assert (row["status"], row["attempts"]) == ("pending", 0)
