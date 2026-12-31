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
import logging
import time
from dataclasses import replace
from typing import Any

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from tests.deadlines import with_one_row_left
from tests.emailit_fakes import FakeAudiences
from tests.integration.helpers.outbox_emailit_tags import tag_rows
from tests.integration.helpers.runtime_jobs import jobs_on
from tests.integration.thank_you_fakes import Invite, an_invite

from app.core.config import Settings
from app.domain.notifications import Notification
from app.domain.thank_you_videos import APPROVED_TAG, RECEIVED_TAG
from app.infra.clients.emailit_audiences import AudienceOutcome, AudiencesPort, GuardedAudiences
from app.infra.db.engine import create_database_engine, web_pool
from app.infra.db.models.platform import OutboxEvent
from app.infra.db.outbox import (
    MAX_ATTEMPTS,
    THANK_YOU_INVITE,
    drain_emailit_tags,
    enqueue,
    enqueue_tag,
    tag_lock_key,
    undelivered,
)
from app.infra.db.outbox_delivery import deliver
from app.infra.jobs import runner
from conftest import settings_on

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


async def drained(engine: AsyncEngine, audiences: AudiencesPort, **kwargs: Any) -> dict[str, int]:
    async with async_sessionmaker(engine)() as session:
        counts = await drain_emailit_tags(session, audiences=audiences, now=AT, **kwargs)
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


async def test_no_tag_is_started_without_time_to_finish_it(db_engine: AsyncEngine) -> None:
    for _ in range(2):
        await queued(db_engine)
    audiences = FakeAudiences()

    counts = await drained(db_engine, audiences, deadline=with_one_row_left())

    assert counts == {"sent": 1, "skipped": 0, "failed": 0}
    assert len(audiences.tags) == 1
    assert sorted((row["status"], row["attempts"]) for row in await tag_rows(db_engine)) == [
        ("pending", 0),
        ("sent", 1),
    ]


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

    async def no_setup(*_: Any) -> bool:
        raise AssertionError("a tag is not a setup")

    await deliver(
        async_sessionmaker(db_engine),
        notifier=None,
        web_push=None,
        settings=Settings(_env_file=None),
        ids=[mine_id],
        audiences=audiences,
        set_up=no_setup,
    )

    assert audiences.tags == [(mine.mentee_email, (RECEIVED_TAG,))]
    statuses = {row["entity_id"]: row["status"] for row in await tag_rows(db_engine)}
    assert statuses == {mine.id: "sent", other.id: "pending"}


@pytest.mark.isolated_db
async def test_a_slow_send_after_a_request_is_recorded_not_cut_off(
    db_engine: AsyncEngine, migrated_database: str
) -> None:
    """Sent on the requests' engine, whose idle limit is lifted for the claim:
    ended there, the tag would be added and still pending, so added again."""
    invite = await queued(db_engine)
    settings = settings_on(migrated_database)
    requests = create_database_engine(
        settings, pool=replace(web_pool(settings), idle_transaction_seconds=1)
    )

    class Slow(FakeAudiences):
        def tag_contact(self, *args: Any, **kwargs: Any) -> Any:
            time.sleep(1.5)
            return super().tag_contact(*args, **kwargs)

    audiences = Slow()
    try:
        async with async_sessionmaker(requests)() as session:
            await drain_emailit_tags(session, audiences=audiences, now=dt.datetime.now(dt.UTC))
            await session.commit()
    finally:
        await requests.dispose()

    assert audiences.tags == [(invite.mentee_email, (RECEIVED_TAG,))]
    assert [row["status"] for row in await tag_rows(db_engine)] == ["sent"]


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

    result = await jobs_on(migrated_database).run("settle-sessions", dry_run=dry_run)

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
        await jobs_on(migrated_database).run("settle-sessions", dry_run=False)

    async with db_engine.connect() as conn:
        emailed = await conn.execute(
            text("SELECT status FROM outbox_events WHERE destination = 'email'")
        )
        assert list(emailed.scalars()) == ["sent"]


async def test_with_emailit_off_the_hourly_sweep_leaves_tags_waiting(
    db_engine: AsyncEngine, migrated_database: str
) -> None:
    await queued(db_engine)

    result = await jobs_on(migrated_database).run("settle-sessions", dry_run=False)

    assert result.counts["tags_sent"] == 0
    (row,) = await tag_rows(db_engine)
    assert (row["status"], row["attempts"]) == ("pending", 0)


async def set_status(engine: AsyncEngine, invite: Invite, status: str, *, remove: bool) -> None:
    """Mark the invite's add (or removal) row ``status``, as a finished drain would."""
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE outbox_events SET status = :s WHERE entity_id = :e "
                "AND (payload ->> 'remove') IS NOT DISTINCT FROM :r"
            ),
            {"s": status, "e": invite.id, "r": "true" if remove else None},
        )


@pytest.mark.isolated_db
async def test_a_contact_another_drain_holds_waits_pending_and_untouched(
    db_engine: AsyncEngine,
) -> None:
    """Two drains never apply one contact's tag at once (the request's and the
    sweep's): the second leaves the row pending, no attempt spent, for later."""
    invite = await an_invite(db_engine)
    await queue_tag(db_engine, invite, APPROVED_TAG)
    audiences = FakeAudiences()
    async with db_engine.connect() as holder:
        await holder.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": tag_lock_key(invite.mentee_id, APPROVED_TAG)},
        )

        held = await drained(db_engine, audiences)

        assert held == {"sent": 0, "skipped": 0, "failed": 0}
        assert audiences.calls == []
        (row,) = await tag_rows(db_engine)
        assert (row["status"], row["attempts"], row["error_detail"]) == ("pending", 0, None)
        await holder.rollback()
    await queue_tag(db_engine, invite, APPROVED_TAG, remove=True)

    released = await drained(db_engine, audiences)

    assert released == {"sent": 1, "skipped": 1, "failed": 0}
    assert audiences.calls == ["untag_contact"]


@pytest.mark.parametrize("status", ["skipped", "failed"])
async def test_a_later_row_that_ended_without_applying_supersedes_nothing(
    db_engine: AsyncEngine, status: str
) -> None:
    """Only a later row that was applied, or still will be, decides the tag."""
    invite = await an_invite(db_engine)
    await queue_tag(db_engine, invite, APPROVED_TAG)
    await queue_tag(db_engine, invite, APPROVED_TAG, remove=True)
    await set_status(db_engine, invite, status, remove=True)
    audiences = FakeAudiences()

    assert await drained(db_engine, audiences) == {"sent": 1, "skipped": 0, "failed": 0}
    assert audiences.tags == [(invite.mentee_email, (APPROVED_TAG,))]


async def test_a_superseded_row_is_logged_as_info_not_as_a_refusal(
    db_engine: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    invite = await an_invite(db_engine)
    await queue_tag(db_engine, invite, APPROVED_TAG)
    await queue_tag(db_engine, invite, APPROVED_TAG, remove=True)
    caplog.set_level(logging.INFO, logger="app.infra.db.outbox")

    await drained(db_engine, FakeAudiences(missing=[invite.mentee_email]))

    levels = {r.getMessage(): r.levelno for r in caplog.records if "emailit tag" in r.getMessage()}
    assert levels == {
        "emailit tag superseded": logging.INFO,
        "emailit tag not removed": logging.WARNING,
    }


async def test_a_removal_for_a_soft_deleted_mentee_reaches_them_but_not_once_erased(
    db_engine: AsyncEngine,
) -> None:
    """Deleted but not yet purged, the Emailit contact still holds its tags;
    purged, the address is a tombstone that reaches nobody."""
    kept, erased = await an_invite(db_engine), await an_invite(db_engine)
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE users SET deleted_at = now() WHERE id IN (:a, :b)"),
            {"a": kept.mentee_id, "b": erased.mentee_id},
        )
        await conn.execute(
            text("UPDATE users SET email = 'deleted-' || id || '@deleted.invalid' WHERE id = :u"),
            {"u": erased.mentee_id},
        )
    for invite in (kept, erased):
        await queue_tag(db_engine, invite, APPROVED_TAG, remove=True)
    audiences = FakeAudiences()

    counts = await drained(db_engine, audiences)

    assert counts == {"sent": 1, "skipped": 1, "failed": 0}
    assert audiences.untagged == [(kept.mentee_email, (APPROVED_TAG,))]


async def test_a_removal_with_no_contact_is_not_an_undelivered_tag(db_engine: AsyncEngine) -> None:
    """No contact means no tag to remove: done, not owed. An add with no
    contact still counts for the alert."""
    added, removed = await an_invite(db_engine), await an_invite(db_engine)
    await queue_tag(db_engine, added, APPROVED_TAG)
    await queue_tag(db_engine, removed, APPROVED_TAG, remove=True)

    await drained(db_engine, FakeAudiences(missing=[added.mentee_email, removed.mentee_email]))

    async with async_sessionmaker(db_engine)() as session:
        counted = await session.scalars(select(OutboxEvent.entity_id).where(undelivered()))
        assert list(counted) == [added.id]


@pytest.mark.isolated_db
async def test_the_superseded_check_reads_its_index_not_the_table(db_engine: AsyncEngine) -> None:
    """The statement the drain really runs, EXPLAINed with its own parameters,
    among many email rows: `ix_outbox_events_tag_contact`, never a scan."""
    invite = await an_invite(db_engine)
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO outbox_events (event_type, entity_type, entity_id, destination, "
                "payload, status) SELECT 'x', 'user', gen_random_uuid(), 'email', "
                "jsonb_build_object('recipient_id', gen_random_uuid()::text), 'sent' "
                "FROM generate_series(1, 5000)"
            )
        )
        await conn.execute(text("ANALYZE outbox_events"))
    await queue_tag(db_engine, invite, APPROVED_TAG)
    captured: list[tuple[str, Any]] = []

    def capture(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_: Any) -> None:
        if "outbox_events" in statement and "LIMIT" in statement and "FOR UPDATE" not in statement:
            captured.append((statement, parameters))

    event.listen(db_engine.sync_engine, "before_cursor_execute", capture)
    try:
        await drained(db_engine, FakeAudiences())
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", capture)
    statement, parameters = captured[0]
    async with db_engine.connect() as conn:
        rows = (await conn.exec_driver_sql(f"EXPLAIN {statement}", parameters)).all()
    plan = "\n".join(row[0] for row in rows)
    assert "ix_outbox_events_tag_contact" in plan, plan
