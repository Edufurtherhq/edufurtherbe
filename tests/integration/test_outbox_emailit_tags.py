"""Emailit contact tags in the outbox (decision 372): queued with the fact that
earns or loses them, added or removed by `drain_emailit_tags`, retried by the
hourly sweep.

**A missing contact is final, not retried**: nothing at Emailit can stop
reminding a contact it does not hold, so the row is `skipped`, never `failed`.
**The latest row for a contact and tag wins**: rows are applied in the order
they were written, and an earlier row retried after a later one is skipped.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from tests.emailit_fakes import FakeAudiences
from tests.integration.thank_you_fakes import Invite, an_invite

from app.core.config import Settings
from app.domain.notifications import Channel, Notification
from app.domain.thank_you_videos import APPROVED_TAG, RECEIVED_TAG
from app.infra.clients.emailit_audiences import AudienceOutcome, AudiencesPort, GuardedAudiences
from app.infra.db.models.platform import OutboxEvent
from app.infra.db.outbox import (
    MAX_ATTEMPTS,
    THANK_YOU_INVITE,
    deliver,
    drain_emailit_tags,
    enqueue,
    enqueue_tag,
    undelivered,
)
from app.infra.jobs import runner
from app.infra.jobs.runner import RuntimeJobs

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

AT = dt.datetime(2026, 12, 3, 10, 0, tzinfo=dt.UTC)


async def queued(engine: AsyncEngine) -> Invite:
    """An invite whose mentee is owed the received tag."""
    invite = await an_invite(engine)
    await queue_tag(engine, invite, RECEIVED_TAG)
    return invite


async def queue_tag(engine: AsyncEngine, invite: Invite, tag: str, *, remove: bool = False) -> None:
    async with async_sessionmaker(engine)() as session:
        await enqueue_tag(
            session,
            entity_type=THANK_YOU_INVITE,
            entity_id=invite.id,
            recipient_id=invite.mentee_id,
            tag=tag,
            remove=remove,
        )
        await session.commit()


async def tag_rows(engine: AsyncEngine) -> list[dict[str, Any]]:
    async with engine.connect() as conn:
        found = await conn.execute(
            text(
                "SELECT event_type, entity_type, entity_id, destination, payload, status, "
                "attempts, error_detail FROM outbox_events WHERE destination = :d "
                "ORDER BY created_at, id"
            ),
            {"d": Channel.EMAILIT_TAG.value},
        )
        return [dict(row) for row in found.mappings()]


async def drained(engine: AsyncEngine, audiences: AudiencesPort) -> dict[str, int]:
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


async def test_a_removal_is_queued_as_a_tag_row_that_says_so(db_engine: AsyncEngine) -> None:
    invite = await an_invite(db_engine)

    await queue_tag(db_engine, invite, APPROVED_TAG, remove=True)

    (row,) = await tag_rows(db_engine)
    assert row["payload"] == {
        "recipient_id": str(invite.mentee_id),
        "tag": APPROVED_TAG,
        "remove": True,
    }


async def test_the_drain_removes_a_tag_once_at_the_recipient_s_address(
    db_engine: AsyncEngine,
) -> None:
    invite = await an_invite(db_engine)
    await queue_tag(db_engine, invite, APPROVED_TAG, remove=True)
    audiences = FakeAudiences()

    first = await drained(db_engine, audiences)
    second = await drained(db_engine, audiences)

    assert first == {"sent": 1, "skipped": 0, "failed": 0}
    assert second == {"sent": 0, "skipped": 0, "failed": 0}
    assert audiences.untagged == [(invite.mentee_email, (APPROVED_TAG,))]
    assert audiences.tags == []
    (row,) = await tag_rows(db_engine)
    assert (row["status"], row["attempts"]) == ("sent", 1)


async def test_a_removal_with_no_contact_at_emailit_is_skipped_and_never_retried(
    db_engine: AsyncEngine,
) -> None:
    invite = await an_invite(db_engine)
    await queue_tag(db_engine, invite, APPROVED_TAG, remove=True)
    missing = FakeAudiences(missing=[invite.mentee_email])

    first = await drained(db_engine, missing)
    await drained(db_engine, missing)

    assert first == {"sent": 0, "skipped": 1, "failed": 0}
    assert missing.calls == ["untag_contact"]
    (row,) = await tag_rows(db_engine)
    assert (row["status"], row["error_detail"]) == ("skipped", AudienceOutcome.NO_CONTACT)


async def test_an_add_then_a_removal_for_one_contact_end_with_the_tag_removed(
    db_engine: AsyncEngine,
) -> None:
    """Approved, then rejected: applied in the order they were written."""
    invite = await an_invite(db_engine)
    await queue_tag(db_engine, invite, APPROVED_TAG)
    await queue_tag(db_engine, invite, APPROVED_TAG, remove=True)
    audiences = FakeAudiences()

    counts = await drained(db_engine, audiences)

    assert audiences.calls == ["untag_contact"]
    assert audiences.untagged == [(invite.mentee_email, (APPROVED_TAG,))]
    assert counts == {"sent": 1, "skipped": 1, "failed": 0}
    statuses = [(r["payload"].get("remove", False), r["status"]) for r in await tag_rows(db_engine)]
    assert sorted(statuses) == [(False, "skipped"), (True, "sent")]


@pytest.mark.isolated_db
async def test_rows_are_applied_in_the_order_they_were_written_not_begun(
    db_engine: AsyncEngine,
) -> None:
    """A removal whose transaction began before the add committed (it waited
    on the invite's lock) is still written after it, so it is still last."""
    invite = await an_invite(db_engine)
    factory = async_sessionmaker(db_engine)
    async with factory() as later:
        await later.execute(text("SELECT 1"))  # its transaction, and `now()`, begin here
        await queue_tag(db_engine, invite, APPROVED_TAG)
        await enqueue_tag(
            later,
            entity_type=THANK_YOU_INVITE,
            entity_id=invite.id,
            recipient_id=invite.mentee_id,
            tag=APPROVED_TAG,
            remove=True,
        )
        await later.commit()
    audiences = FakeAudiences()

    await drained(db_engine, audiences)

    assert audiences.calls == ["untag_contact"]
    assert audiences.tags == []


async def test_an_add_retried_after_its_removal_is_skipped_not_applied(
    db_engine: AsyncEngine,
) -> None:
    """The add was refused, the removal went through: the retry must not put
    back a tag the later row took away."""
    invite = await an_invite(db_engine)
    await queue_tag(db_engine, invite, APPROVED_TAG)
    audiences = FakeAudiences(fail_at_call=1)
    assert await drained(db_engine, audiences) == {"sent": 0, "skipped": 0, "failed": 1}
    await queue_tag(db_engine, invite, APPROVED_TAG, remove=True)

    counts = await drained(db_engine, audiences)

    assert counts == {"sent": 1, "skipped": 1, "failed": 0}
    assert audiences.calls == ["tag_contact", "untag_contact"]
    assert audiences.tags == []
    rows = {r["payload"].get("remove", False): r for r in await tag_rows(db_engine)}
    assert (rows[False]["status"], rows[False]["error_detail"]) == ("skipped", "superseded")
    assert rows[True]["status"] == "sent"


async def test_a_later_row_for_another_tag_or_contact_supersedes_nothing(
    db_engine: AsyncEngine,
) -> None:
    mine, other = await an_invite(db_engine), await an_invite(db_engine)
    await queue_tag(db_engine, mine, APPROVED_TAG)
    await queue_tag(db_engine, mine, RECEIVED_TAG, remove=True)
    await queue_tag(db_engine, other, APPROVED_TAG, remove=True)
    audiences = FakeAudiences()

    counts = await drained(db_engine, audiences)

    assert counts == {"sent": 3, "skipped": 0, "failed": 0}
    assert audiences.tags == [(mine.mentee_email, (APPROVED_TAG,))]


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

    assert down.calls == ["tag_contact"] * MAX_ATTEMPTS
    (row,) = await tag_rows(db_engine)
    assert (row["status"], row["attempts"]) == ("failed", MAX_ATTEMPTS)


async def test_no_contact_at_emailit_is_skipped_and_never_retried(db_engine: AsyncEngine) -> None:
    invite = await queued(db_engine)
    missing = FakeAudiences(missing=[invite.mentee_email])

    first = await drained(db_engine, missing)
    await drained(db_engine, missing)

    assert first == {"sent": 0, "skipped": 1, "failed": 0}
    assert missing.calls == ["tag_contact"]
    (row,) = await tag_rows(db_engine)
    assert (row["status"], row["attempts"], row["error_detail"]) == (
        "skipped",
        1,
        AudienceOutcome.NO_CONTACT,
    )


async def test_outside_production_an_unlisted_recipient_is_skipped_and_never_retried(
    db_engine: AsyncEngine,
) -> None:
    """Decision 378: the guard's skip is final like no contact, and is not a
    delivery failure, so the admin alert never counts it."""
    await queued(db_engine)
    inner = FakeAudiences()
    guarded = GuardedAudiences(inner, reaches=lambda _address: False)

    first = await drained(db_engine, guarded)
    again = await drained(db_engine, guarded)

    assert first == {"sent": 0, "skipped": 1, "failed": 0}
    assert again == {"sent": 0, "skipped": 0, "failed": 0}
    assert inner.calls == []
    (row,) = await tag_rows(db_engine)
    assert (row["status"], row["attempts"], row["error_detail"]) == (
        "skipped",
        1,
        AudienceOutcome.SKIPPED_OUTSIDE_PRODUCTION,
    )
    async with async_sessionmaker(db_engine)() as session:
        counted = await session.scalar(
            select(func.count()).select_from(OutboxEvent).where(undelivered())
        )
    assert counted == 0


async def test_a_row_that_cannot_be_read_fails_alone_and_the_sweep_goes_on(
    db_engine: AsyncEngine,
) -> None:
    """One bad row is that row's failure, as a message's context is in `drain`."""
    bad, good = await queued(db_engine), await queued(db_engine)
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE outbox_events SET payload = '{}' WHERE entity_id = :e"), {"e": bad.id}
        )
    audiences = FakeAudiences()

    counts = await drained(db_engine, audiences)

    assert counts == {"sent": 1, "skipped": 0, "failed": 1}
    assert audiences.tags == [(good.mentee_email, (RECEIVED_TAG,))]
    statuses = {
        row["entity_id"]: (row["status"], row["attempts"]) for row in await tag_rows(db_engine)
    }
    assert statuses == {bad.id: ("pending", 1), good.id: ("sent", 1)}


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


async def test_a_tag_sweep_that_raises_keeps_the_messages_already_sent(
    db_engine: AsyncEngine, migrated_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The email and push marks are committed before the tags are tried, so
    a tag failure cannot roll them back and send the email again."""
    invite = await queued(db_engine)
    async with async_sessionmaker(db_engine)() as session:
        await enqueue(
            session,
            Notification.THANK_YOU_VIDEO_RECEIVED,
            entity_type=THANK_YOU_INVITE,
            entity_id=invite.id,
            recipient_ids=(invite.mentor_id,),
        )
        await session.commit()

    async def broken(*_args: object, **_kwargs: object) -> dict[str, int]:
        raise RuntimeError("tag sweep broke")

    monkeypatch.setattr(runner, "audiences_for", lambda _settings: FakeAudiences())
    monkeypatch.setattr(runner, "drain_emailit_tags", broken)

    with pytest.raises(RuntimeError, match="tag sweep broke"):
        await RuntimeJobs(
            Settings(_env_file=None, database_url=SecretStr(migrated_database))  # type: ignore[call-arg]
        ).run("settle-sessions", dry_run=False)

    async with db_engine.connect() as conn:
        emailed = await conn.execute(
            text("SELECT status FROM outbox_events WHERE destination = 'email'")
        )
        assert list(emailed.scalars()) == ["sent"]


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
