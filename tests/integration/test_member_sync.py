"""Every member mirrored as an Emailit contact (decision 377): queued in the
outbox, computed at send time, never resubscribing, never for an admin.

Each test makes its own people and reads only its own rows: another suite may
share the database, so the drain's other rows are filtered out by address.
"""

from __future__ import annotations

import datetime as dt
import time
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from tests.emailit_fakes import FakeAudiences
from tests.integration.factories import add_session

from app.core.config import Settings
from app.domain.enums import AdminRole, PrimaryRole
from app.domain.member_sync import MemberAudiences, Milestone, ObservedContact, ObservedSubscriber
from app.infra.clients.emailit_audiences import AudienceOutcome, OptOutRestoreFailedError
from app.infra.db.member_sync import (
    OPTED_OUT,
    OUTSIDE_PRODUCTION,
    enqueue_member_sync,
    member_facts,
    reconcile_members,
    sync_member,
)
from app.infra.db.outbox import (
    MAX_ATTEMPTS,
    MEMBER_CHANNELS,
    _pending,
    drain_member_sync,
    forget_unsent_about,
)
from app.infra.db.provisioning_store import ProvisioningStore
from conftest import (
    add_user,
    api_token,
    bearer,
    build_api_app,
    client_for,
    finish_onboarding,
    give_mentee_answers,
)

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

NOW = dt.datetime.now(dt.UTC)
TARGETS = MemberAudiences(complete="aud_done", incomplete="aud_todo")
READY: dict[str, Any] = {
    "emailit_api_key": SecretStr("secret_test-emailit-key"),
    "emailit_member_audience_complete_id": TARGETS.complete,
    "emailit_member_audience_incomplete_id": TARGETS.incomplete,
}
ON = Settings(_env_file=None, emailit_member_sync_enabled=True, **READY)
OFF = Settings(_env_file=None, **READY)


def factory(engine: AsyncEngine) -> async_sessionmaker[Any]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def sql(engine: AsyncEngine, statement: str, **params: Any) -> None:
    async with engine.begin() as conn:
        await conn.execute(text(statement), params)


async def member(
    engine: AsyncEngine,
    *,
    email: str | None = None,
    first: str | None = "Ada",
    role: str = "mentee",
    goal: bool = True,
    onboarded: bool = False,
    auth_id: UUID | None = None,
) -> tuple[UUID, str]:
    address = email or f"sync-{uuid4()}@example.test"
    async with engine.begin() as conn:
        user_id = await add_user(
            conn, address, first_name=first, last_name="Obi", primary_role=role, auth_id=auth_id
        )
        if goal:
            await conn.execute(
                text("INSERT INTO mentee_goals (user_id) VALUES (:u)"), {"u": user_id}
            )
        if onboarded:
            await finish_onboarding(conn, user_id)
    return user_id, address


async def approve(engine: AsyncEngine, user_id: UUID) -> None:
    await sql(
        engine,
        "INSERT INTO mentor_profiles (user_id, headline, approval_status, listing_status) "
        "VALUES (:u, 'M', 'approved', 'listed')",
        u=user_id,
    )


async def rows_of(engine: AsyncEngine, user_id: UUID) -> list[dict[str, Any]]:
    async with engine.connect() as conn:
        found = await conn.execute(
            text(
                "SELECT event_type, status, attempts, error_detail FROM outbox_events "
                "WHERE entity_id = :u AND destination = 'emailit_member' ORDER BY created_at"
            ),
            {"u": user_id},
        )
        return [dict(r) for r in found.mappings()]


async def queue(engine: AsyncEngine, *user_ids: UUID, settings: Settings = ON) -> None:
    async with factory(engine)() as session:
        await enqueue_member_sync(session, user_ids, settings=settings)
        await session.commit()


async def drain(
    engine: AsyncEngine,
    audiences: FakeAudiences,
    *,
    limit: int = 100_000,
    deadline: float | None = None,
) -> dict[str, int]:
    """Everything pending, whoever queued it: other tests' rows included."""
    async with factory(engine)() as session:
        counts = await drain_member_sync(
            session, audiences=audiences, targets=TARGETS, now=NOW, limit=limit, deadline=deadline
        )
        await session.commit()
        return counts


def calls_for(audiences: FakeAudiences, email: str) -> dict[str, list[Any]]:
    return {
        "contacts": [c for c in audiences.contacts if c.email == email],
        "added": [a for e, a in audiences.added if e == email],
        "removed": [a for e, a in audiences.removed if e == email],
        "tags": [t for e, t in audiences.tags if e == email],
        "untagged": [t for e, t in audiences.untagged if e == email],
    }


# --------------------------------------------------------------------------
# Queueing
# --------------------------------------------------------------------------


async def test_off_queues_nothing(db_engine: AsyncEngine) -> None:
    user_id, _ = await member(db_engine)

    await queue(db_engine, user_id, settings=OFF)

    assert await rows_of(db_engine, user_id) == []


async def test_on_queues_one_row_however_often_asked(db_engine: AsyncEngine) -> None:
    user_id, _ = await member(db_engine)

    await queue(db_engine, user_id)
    await queue(db_engine, user_id, user_id)

    assert await rows_of(db_engine, user_id) == [
        {
            "event_type": "emailit_member_sync",
            "status": "pending",
            "attempts": 0,
            "error_detail": None,
        }
    ]


@pytest.mark.isolated_db
async def test_a_change_while_a_drain_holds_the_row_gets_a_fresh_row(
    db_engine: AsyncEngine,
) -> None:
    """The drain holds its row while it reads the member and calls Emailit; a
    change committed then is not in what it read, so it queues its own row
    instead of leaning on one about to be marked sent."""
    user_id, _ = await member(db_engine)
    await queue(db_engine, user_id)

    async with factory(db_engine)() as drainer:
        held = await _pending(drainer, MEMBER_CHANNELS, entity_id=user_id, kind=None, ids=None)
        assert len(held) == 1
        await queue(db_engine, user_id)
        await drainer.rollback()

    assert [r["status"] for r in await rows_of(db_engine, user_id)] == ["pending", "pending"]


async def test_more_ids_than_one_statement_takes_still_queue_each_member_once(
    db_engine: AsyncEngine,
) -> None:
    """A first backfill passes every member at once: past asyncpg's 32,767
    bind parameters a single statement is refused, so the ids go in chunks."""
    queued, fresh = (await member(db_engine))[0], (await member(db_engine))[0]
    await queue(db_engine, queued)

    await queue(db_engine, *[uuid4() for _ in range(40_000)], queued, fresh)

    assert [r["status"] for r in await rows_of(db_engine, queued)] == ["pending"]
    assert [r["status"] for r in await rows_of(db_engine, fresh)] == ["pending"]


async def test_an_id_that_is_nobody_queues_nothing(db_engine: AsyncEngine) -> None:
    nobody = uuid4()

    await queue(db_engine, nobody)

    assert await rows_of(db_engine, nobody) == []


async def test_the_purge_forgets_a_pending_sync(db_engine: AsyncEngine) -> None:
    user_id, _ = await member(db_engine)
    await queue(db_engine, user_id)

    async with factory(db_engine)() as session:
        await forget_unsent_about(session, user_id)
        await session.commit()

    assert await rows_of(db_engine, user_id) == []


# --------------------------------------------------------------------------
# Sending
# --------------------------------------------------------------------------


async def test_an_onboarded_mentee_joins_complete_with_their_role(db_engine: AsyncEngine) -> None:
    user_id, email = await member(db_engine, first="Ada & <b>Co</b>", onboarded=True)
    await queue(db_engine, user_id)
    audiences = FakeAudiences()

    await drain(db_engine, audiences)

    sent = calls_for(audiences, email)
    assert len(sent["contacts"]) == 1
    contact = sent["contacts"][0]
    # Escaped: Emailit renders a name raw.
    assert (contact.first_name, contact.last_name) == ("Ada &amp; &lt;b&gt;Co&lt;/b&gt;", "Obi")
    assert contact.custom_fields == {"role": "mentee"}
    assert sent["added"] == ["aud_done"]
    assert sent["removed"] == ["aud_todo"]
    assert sent["tags"] == [("role-mentee",)]
    assert sent["untagged"] == [("role-mentor",)]
    assert [r["status"] for r in await rows_of(db_engine, user_id)] == ["sent"]


async def test_a_new_member_joins_incomplete(db_engine: AsyncEngine) -> None:
    user_id, email = await member(db_engine, goal=False, role="mentor")
    await queue(db_engine, user_id)
    audiences = FakeAudiences()

    await drain(db_engine, audiences)

    sent = calls_for(audiences, email)
    assert sent["added"] == ["aud_todo"]
    assert sent["removed"] == ["aud_done"]
    assert sent["contacts"][0].custom_fields == {"role": "mentor"}


async def test_an_approved_mentor_with_a_goal_is_both(db_engine: AsyncEngine) -> None:
    user_id, email = await member(db_engine, onboarded=True)
    await approve(db_engine, user_id)
    await queue(db_engine, user_id)
    audiences = FakeAudiences()

    await drain(db_engine, audiences)

    sent = calls_for(audiences, email)
    assert sent["contacts"][0].custom_fields == {"role": "both"}
    assert sent["tags"] == [("role-mentee", "role-mentor")]
    assert sent["untagged"] == []


async def test_a_member_who_opted_out_is_never_moved_into_the_other_audience(
    db_engine: AsyncEngine,
) -> None:
    """An unsubscribe link turned off "not complete"; adding them to
    "complete" would subscribe them again."""
    user_id, email = await member(db_engine, onboarded=True)
    await queue(db_engine, user_id)
    audiences = FakeAudiences(standings={(email, "aud_todo"): AudienceOutcome.SKIPPED_UNSUBSCRIBED})

    await drain(db_engine, audiences)

    sent = calls_for(audiences, email)
    assert sent["added"] == [] and sent["removed"] == []
    assert len(sent["contacts"]) == 1 and sent["tags"] == [("role-mentee",)]
    assert [r["error_detail"] for r in await rows_of(db_engine, user_id)] == [OPTED_OUT]


async def test_the_contact_is_read_when_sent_not_when_queued(db_engine: AsyncEngine) -> None:
    user_id, email = await member(db_engine)
    await queue(db_engine, user_id)
    await sql(db_engine, "UPDATE users SET first_name = 'Adaeze' WHERE id = :u", u=user_id)
    audiences = FakeAudiences()

    await drain(db_engine, audiences)

    assert [c.first_name for c in calls_for(audiences, email)["contacts"]] == ["Adaeze"]


async def test_a_deleted_member_leaves_both_audiences_and_keeps_the_contact(
    db_engine: AsyncEngine,
) -> None:
    user_id, email = await member(db_engine, onboarded=True)
    await sql(
        db_engine,
        "UPDATE users SET deleted_at = now(), deletion_purge_at = now() + interval '30 days' "
        "WHERE id = :u",
        u=user_id,
    )
    await queue(db_engine, user_id)
    audiences = FakeAudiences()

    await drain(db_engine, audiences)

    sent = calls_for(audiences, email)
    assert sent["contacts"] == [] and sent["added"] == []
    assert sorted(sent["removed"]) == ["aud_done", "aud_todo"]
    assert email not in audiences.deleted
    assert [r["status"] for r in await rows_of(db_engine, user_id)] == ["sent"]


async def test_an_admin_is_never_mirrored(db_engine: AsyncEngine) -> None:
    user_id, email = await member(db_engine, onboarded=True)
    await sql(
        db_engine,
        "INSERT INTO admin_users (user_id, admin_role) VALUES (:u, 'mentor_approval')",
        u=user_id,
    )
    await queue(db_engine, user_id)
    audiences = FakeAudiences()

    await drain(db_engine, audiences)

    sent = calls_for(audiences, email)
    assert sent["contacts"] == [] and sent["added"] == [] and sent["tags"] == []
    assert sorted(sent["removed"]) == ["aud_done", "aud_todo"]


async def test_an_erased_account_is_skipped(db_engine: AsyncEngine) -> None:
    user_id, email = await member(db_engine)
    await queue(db_engine, user_id)
    await sql(
        db_engine,
        "UPDATE users SET deleted_at = now(), deletion_purge_at = NULL WHERE id = :u",
        u=user_id,
    )
    audiences = FakeAudiences()

    await drain(db_engine, audiences)

    assert all(not calls for calls in calls_for(audiences, email).values())
    assert [r["status"] for r in await rows_of(db_engine, user_id)] == ["skipped"]


async def test_a_deleted_account_never_touches_the_live_owner_of_its_address(
    db_engine: AsyncEngine,
) -> None:
    gone, email = await member(db_engine)
    await sql(
        db_engine,
        "UPDATE users SET deleted_at = now(), deletion_purge_at = now() + interval '30 days' "
        "WHERE id = :u",
        u=gone,
    )
    await member(db_engine, email=email)
    await queue(db_engine, gone)
    audiences = FakeAudiences()

    await drain(db_engine, audiences)

    assert calls_for(audiences, email)["removed"] == []
    assert [r["status"] for r in await rows_of(db_engine, gone)] == ["skipped"]


async def test_a_refusal_is_retried_by_the_outbox(db_engine: AsyncEngine) -> None:
    user_id, email = await member(db_engine)
    await queue(db_engine, user_id)

    counts = await drain(db_engine, FakeAudiences(fail_for=[email]))

    assert counts["failed"] >= 1
    [row] = await rows_of(db_engine, user_id)
    assert (row["status"], row["attempts"]) == ("pending", 1)
    assert row["error_detail"] == "emailit POST failed with 500"
    assert email not in (row["error_detail"] or "")


async def test_an_opt_out_that_could_not_be_restored_is_not_retried(
    db_engine: AsyncEngine,
) -> None:
    """A retry would read the member as subscribed and never know."""
    user_id, email = await member(db_engine)
    await queue(db_engine, user_id)

    await drain(
        db_engine, FakeAudiences(fail_for=[email], error=OptOutRestoreFailedError("restore it"))
    )

    [row] = await rows_of(db_engine, user_id)
    assert (row["status"], row["attempts"]) == ("failed", 1)
    assert row["attempts"] < MAX_ATTEMPTS


async def test_a_sweep_sends_no_more_than_its_limit(db_engine: AsyncEngine) -> None:
    people = [(await member(db_engine))[0] for _ in range(3)]
    await queue(db_engine, *people)

    counts = await drain(db_engine, FakeAudiences(), limit=2)

    assert sum(counts.values()) == 2


async def test_a_sweep_past_its_deadline_starts_nobody(db_engine: AsyncEngine) -> None:
    user_id, email = await member(db_engine)
    await queue(db_engine, user_id)
    audiences = FakeAudiences()

    await drain(db_engine, audiences, deadline=time.monotonic() - 1)

    assert calls_for(audiences, email)["contacts"] == []
    assert [r["status"] for r in await rows_of(db_engine, user_id)] == ["pending"]


# --------------------------------------------------------------------------
# The nightly reconcile
# --------------------------------------------------------------------------


def observed(email: str, audience: str, **values: Any) -> tuple[str, ObservedSubscriber]:
    found = {"subscribed": True, "first_name": "Ada", "last_name": "Obi", "role": "mentee"}
    return email, ObservedSubscriber(audience, **(found | values))


async def test_the_reconcile_reads_the_role_from_the_contact(db_engine: AsyncEngine) -> None:
    """Emailit's subscriber list sends ``custom_fields: {}`` though the contact
    holds the role (production, 2026-12-16); the role comes from the contact."""
    in_step, in_step_email = await member(db_engine, onboarded=True)
    wrong, wrong_email = await member(db_engine, onboarded=True)
    audiences = FakeAudiences(
        listed={
            "aud_done": [
                observed(in_step_email, "aud_done", role=None),
                observed(wrong_email, "aud_done", role=None),
            ]
        },
        held={in_step_email: ObservedContact("mentee"), wrong_email: ObservedContact("mentor")},
    )

    async with factory(db_engine)() as session:
        counts = await reconcile_members(session, audiences=audiences, targets=TARGETS, settings=ON)
        await session.commit()

    assert await rows_of(db_engine, in_step) == []
    assert len(await rows_of(db_engine, wrong)) == 1
    assert counts["drifted"] == 1


async def test_the_reconcile_queues_only_who_drifted(db_engine: AsyncEngine) -> None:
    in_step, in_step_email = await member(db_engine, onboarded=True)
    renamed, renamed_email = await member(db_engine, onboarded=True)
    missing, _ = await member(db_engine)
    opted_out, opted_out_email = await member(db_engine)
    audiences = FakeAudiences(
        listed={
            "aud_done": [
                observed(in_step_email, "aud_done"),
                observed(renamed_email, "aud_done", first_name="Old"),
                observed("stranger@example.test", "aud_done"),
            ],
            "aud_todo": [observed(opted_out_email, "aud_todo", subscribed=False)],
        }
    )

    async with factory(db_engine)() as session:
        counts = await reconcile_members(session, audiences=audiences, targets=TARGETS, settings=ON)
        await session.commit()

    assert await rows_of(db_engine, in_step) == []
    assert await rows_of(db_engine, opted_out) == []
    assert len(await rows_of(db_engine, renamed)) == 1
    assert len(await rows_of(db_engine, missing)) == 1
    assert counts["unknown"] >= 1
    assert counts["drifted"] >= 2


# --------------------------------------------------------------------------
# What queues a sync
# --------------------------------------------------------------------------


async def test_a_first_sign_in_queues_the_new_member(
    db_engine: AsyncEngine, api_storage: Any
) -> None:
    auth_id = uuid4()
    app = build_api_app(db_engine, api_storage, ON)

    async with client_for(app) as client:
        response = await client.get(
            "/api/v1/me", headers=bearer(api_token(auth_id, email=f"{auth_id}@example.test"))
        )

    assert response.status_code == 200, response.text
    user_id = UUID(response.json()["id"])
    assert [r["status"] for r in await rows_of(db_engine, user_id)] == ["pending"]


async def test_a_first_sign_in_queues_nothing_while_off(
    db_engine: AsyncEngine, api_client: httpx.AsyncClient
) -> None:
    auth_id = uuid4()

    response = await api_client.get(
        "/api/v1/me", headers=bearer(api_token(auth_id, email=f"{auth_id}@example.test"))
    )

    assert await rows_of(db_engine, UUID(response.json()["id"])) == []


async def test_finishing_onboarding_queues_the_move(
    db_engine: AsyncEngine, api_storage: Any
) -> None:
    auth_id = uuid4()
    user_id, _ = await member(db_engine, auth_id=auth_id)
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO user_profiles (user_id, about_me) VALUES (:u, 'Hi')"),
            {"u": user_id},
        )
        await give_mentee_answers(conn, user_id)
    app = build_api_app(db_engine, api_storage, ON)

    async with client_for(app) as client:
        response = await client.post(
            "/api/v1/me/onboarding/completion", headers=bearer(api_token(auth_id))
        )

    assert response.status_code == 201, response.text
    assert [r["status"] for r in await rows_of(db_engine, user_id)] == ["pending"]


async def test_a_contact_opted_out_of_everything_is_recorded_and_settles(
    db_engine: AsyncEngine,
) -> None:
    """Emailit's contact-level unsubscribe keeps them out of every audience,
    so they are in neither list: recorded once, not re-queued every night."""
    settled, _ = await member(db_engine)
    fresh, _ = await member(db_engine)
    await queue(db_engine, settled)
    await drain(db_engine, FakeAudiences(outcome=AudienceOutcome.SKIPPED_UNSUBSCRIBED))

    async with factory(db_engine)() as session:
        await reconcile_members(session, audiences=FakeAudiences(), targets=TARGETS, settings=ON)
        await session.commit()

    assert await rows_of(db_engine, settled) == [
        {
            "event_type": "emailit_member_sync",
            "status": "skipped",
            "attempts": 1,
            "error_detail": OPTED_OUT,
        }
    ]
    assert [r["status"] for r in await rows_of(db_engine, fresh)] == ["pending"]


async def test_a_later_sync_that_went_through_unsettles_the_opt_out(
    db_engine: AsyncEngine,
) -> None:
    user_id, _ = await member(db_engine)
    await queue(db_engine, user_id)
    await drain(db_engine, FakeAudiences(outcome=AudienceOutcome.SKIPPED_UNSUBSCRIBED))
    await queue(db_engine, user_id)
    await drain(db_engine, FakeAudiences())

    async with factory(db_engine)() as session:
        await reconcile_members(session, audiences=FakeAudiences(), targets=TARGETS, settings=ON)
        await session.commit()

    # Sorted: every test shares one transaction, so `now()` ties every row's
    # `created_at` and their order is not defined.
    assert sorted(r["status"] for r in await rows_of(db_engine, user_id)) == [
        "pending",
        "sent",
        "skipped",
    ]


async def test_outside_production_an_unlisted_member_is_recorded_and_settles(
    db_engine: AsyncEngine,
) -> None:
    """The guard sent Emailit nothing (decision 378): a skip, not a sync, and
    not re-queued every night."""
    settled, _ = await member(db_engine)
    fresh, _ = await member(db_engine)
    await queue(db_engine, settled)
    counts = await drain(
        db_engine, FakeAudiences(outcome=AudienceOutcome.SKIPPED_OUTSIDE_PRODUCTION)
    )

    async with factory(db_engine)() as session:
        await reconcile_members(session, audiences=FakeAudiences(), targets=TARGETS, settings=ON)
        await session.commit()

    assert counts["outside_production"] >= 1 and counts["synced"] == 0
    assert await rows_of(db_engine, settled) == [
        {
            "event_type": "emailit_member_sync",
            "status": "skipped",
            "attempts": 1,
            "error_detail": OUTSIDE_PRODUCTION,
        }
    ]
    assert [r["status"] for r in await rows_of(db_engine, fresh)] == ["pending"]


async def test_a_member_listed_since_is_no_longer_settled(db_engine: AsyncEngine) -> None:
    """Listing an address later lets the reconcile pick the member up."""
    user_id, email = await member(db_engine, email=f"sync-{uuid4()}@school.example")
    await queue(db_engine, user_id)
    await drain(db_engine, FakeAudiences(outcome=AudienceOutcome.SKIPPED_OUTSIDE_PRODUCTION))
    listed = ON.model_copy(update={"nonprod_allowed_recipients": [email]})

    async with factory(db_engine)() as session:
        await reconcile_members(
            session, audiences=FakeAudiences(), targets=TARGETS, settings=listed
        )
        await session.commit()

    assert sorted(r["status"] for r in await rows_of(db_engine, user_id)) == [
        "pending",
        "skipped",
    ]


async def test_in_production_an_outside_production_skip_is_not_settled(
    db_engine: AsyncEngine,
) -> None:
    """Production has no guard: a skip written outside production (a copied
    database, or a row from before going live) is drift, so it is re-queued."""
    user_id, _ = await member(db_engine)
    await queue(db_engine, user_id)
    await drain(db_engine, FakeAudiences(outcome=AudienceOutcome.SKIPPED_OUTSIDE_PRODUCTION))
    production = ON.model_copy(update={"environment": "production"})

    async with factory(db_engine)() as session:
        await reconcile_members(
            session, audiences=FakeAudiences(), targets=TARGETS, settings=production
        )
        await session.commit()

    assert sorted(r["status"] for r in await rows_of(db_engine, user_id)) == [
        "pending",
        "skipped",
    ]


async def test_names_are_sent_without_surrounding_space(db_engine: AsyncEngine) -> None:
    user_id, email = await member(db_engine, first="  Ada ")
    await queue(db_engine, user_id)
    audiences = FakeAudiences()

    await drain(db_engine, audiences)

    [contact] = calls_for(audiences, email)["contacts"]
    assert (contact.first_name, contact.last_name) == ("Ada", "Obi")


# --------------------------------------------------------------------------
# The provisioning script
# --------------------------------------------------------------------------


async def test_provisioning_a_new_member_queues_a_sync(db_engine: AsyncEngine) -> None:
    store = ProvisioningStore(db_engine, settings=ON)

    user_id = await store.insert_user(
        email=f"prov-{uuid4()}@example.test",
        first_name="Ada",
        role=PrimaryRole.MENTEE,
        auth_id=uuid4(),
    )

    assert [r["status"] for r in await rows_of(db_engine, user_id)] == ["pending"]


async def test_granting_an_admin_role_queues_their_removal(db_engine: AsyncEngine) -> None:
    user_id, _ = await member(db_engine)
    store = ProvisioningStore(db_engine, settings=ON)

    assert await store.grant_admin(user_id, AdminRole.MENTOR_APPROVAL)

    assert [r["status"] for r in await rows_of(db_engine, user_id)] == ["pending"]


async def test_provisioning_queues_nothing_while_off(db_engine: AsyncEngine) -> None:
    user_id, _ = await member(db_engine)
    store = ProvisioningStore(db_engine, settings=OFF)

    await store.grant_admin(user_id, AdminRole.MENTOR_APPROVAL)
    created = await store.insert_user(
        email=f"prov-{uuid4()}@example.test",
        first_name="Ada",
        role=PrimaryRole.MENTEE,
        auth_id=uuid4(),
    )

    assert await rows_of(db_engine, user_id) == []
    assert await rows_of(db_engine, created) == []


# --------------------------------------------------------------------------
# The backfill script
# --------------------------------------------------------------------------


class _Kept:
    """The test's engine, which the script must not dispose."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    async def dispose(self) -> None:
        return None


async def test_the_backfill_applies_and_counts_an_opt_out(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import argparse
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "scripts" / "backfill_emailit_members.py"
    spec = importlib.util.spec_from_file_location("backfill_emailit_members", path)
    assert spec is not None and spec.loader is not None
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    user_id, _ = await member(db_engine)
    monkeypatch.setattr(script, "get_settings", lambda: ON)
    monkeypatch.setattr(
        script,
        "audiences_for",
        lambda _s: FakeAudiences(outcome=AudienceOutcome.SKIPPED_UNSUBSCRIBED),
    )
    monkeypatch.setattr(script, "create_database_engine", lambda _s: _Kept(db_engine))
    monkeypatch.setattr(script, "create_session_factory", lambda kept: factory(kept.engine))

    code = await script.run(argparse.Namespace(apply=True))

    assert code == script.EXIT_OK
    assert "opted_out" in capsys.readouterr().out
    assert [r["error_detail"] for r in await rows_of(db_engine, user_id)] == [OPTED_OUT]


# --------------------------------------------------------------------------
# Lifecycle milestones (decision 380)
# --------------------------------------------------------------------------

LAUNCH = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)


async def facts_of(engine: AsyncEngine, user_id: UUID, launch: dt.datetime | None = LAUNCH) -> Any:
    async with factory(engine)() as session:
        return (await member_facts(session, (user_id,), lifecycle_from=launch))[user_id]


async def test_a_new_member_has_no_milestone_yet(db_engine: AsyncEngine) -> None:
    user_id, _ = await member(db_engine, goal=False)

    found = await facts_of(db_engine, user_id)

    assert found.lifecycle
    assert found.milestones == frozenset()


async def test_each_milestone_is_read_from_the_database(db_engine: AsyncEngine) -> None:
    mentee, _ = await member(db_engine, onboarded=True)
    mentor, _ = await member(db_engine, role="mentor", goal=False)
    await approve(db_engine, mentor)
    await sql(
        db_engine, "UPDATE mentor_profiles SET submitted_at = now() WHERE user_id = :u", u=mentor
    )
    await add_session(
        db_engine,
        mentor,
        mentee=mentee,
        status="no_show",
        attendance="attended",
        mentee_attendance="no_show",
    )
    await add_session(
        db_engine,
        mentor,
        mentee=mentee,
        status="completed",
        attendance="attended",
        mentee_attendance="attended",
    )

    mentee_facts = await facts_of(db_engine, mentee)
    mentor_facts = await facts_of(db_engine, mentor)

    assert mentee_facts.milestones == {
        Milestone.ONBOARDING_STARTED,
        Milestone.FIRST_SESSION_BOOKED,
        Milestone.SESSION_ATTENDED,
        Milestone.SESSION_MISSED,
    }
    assert mentor_facts.milestones == {
        Milestone.MENTOR_APPLIED,
        Milestone.MENTOR_APPROVED,
        Milestone.SESSION_ATTENDED,
    }


async def test_a_member_from_before_the_launch_is_not_lifecycle(db_engine: AsyncEngine) -> None:
    user_id, _ = await member(db_engine)

    later = await facts_of(
        db_engine, user_id, launch=dt.datetime.now(dt.UTC) + dt.timedelta(days=1)
    )
    off = await facts_of(db_engine, user_id, launch=None)

    assert not later.lifecycle
    assert not off.lifecycle


async def test_the_sync_adds_owed_lifecycle_tags(db_engine: AsyncEngine) -> None:
    user_id, email = await member(db_engine, onboarded=True)
    audiences = FakeAudiences()
    targets = MemberAudiences(complete="aud_done", incomplete="aud_todo", lifecycle_from=LAUNCH)

    async with factory(db_engine)() as session:
        await sync_member(session, user_id, audiences=audiences, targets=targets)

    assert (email, ("onboarding-started", "role-mentee")) in audiences.tags


async def test_the_reconcile_repairs_a_missing_lifecycle_tag(db_engine: AsyncEngine) -> None:
    owed, owed_email = await member(db_engine, onboarded=True)
    holding, holding_email = await member(db_engine, onboarded=True)
    tagged = frozenset({"onboarding-started"})
    audiences = FakeAudiences(
        listed={
            "aud_done": [observed(owed_email, "aud_done"), observed(holding_email, "aud_done")]
        },
        held={
            owed_email: ObservedContact("mentee"),
            holding_email: ObservedContact("mentee", tagged),
        },
    )
    targets = MemberAudiences(complete="aud_done", incomplete="aud_todo", lifecycle_from=LAUNCH)

    async with factory(db_engine)() as session:
        await reconcile_members(session, audiences=audiences, targets=targets, settings=ON)
        await session.commit()

    assert len(await rows_of(db_engine, owed)) == 1
    assert await rows_of(db_engine, holding) == []


async def test_a_request_never_confirmed_is_not_a_booking(db_engine: AsyncEngine) -> None:
    """A tag is never taken back, so only a session the mentor said yes to
    counts: a request waiting, declined or expired is not one."""
    mentor, _ = await member(db_engine, role="mentor", goal=False)
    mentee, _ = await member(db_engine)
    for days_ago, status in enumerate(("pending_mentor_approval", "declined", "expired"), 2):
        await add_session(
            db_engine, mentor, mentee=mentee, status=status, participant=False, days_ago=days_ago
        )

    assert Milestone.FIRST_SESSION_BOOKED not in (await facts_of(db_engine, mentee)).milestones

    await add_session(db_engine, mentor, mentee=mentee, status="confirmed", participant=False)

    assert Milestone.FIRST_SESSION_BOOKED in (await facts_of(db_engine, mentee)).milestones


async def test_a_withdrawn_application_is_not_applied(db_engine: AsyncEngine) -> None:
    mentor, _ = await member(db_engine, role="mentor", goal=False)
    await approve(db_engine, mentor)
    await sql(
        db_engine,
        "UPDATE mentor_profiles SET submitted_at = now(), approval_status = 'pending', "
        "deleted_at = now() WHERE user_id = :u",
        u=mentor,
    )

    assert Milestone.MENTOR_APPLIED not in (await facts_of(db_engine, mentor)).milestones


async def test_a_migrated_account_is_never_lifecycle(db_engine: AsyncEngine) -> None:
    """Whatever its date: a late-loaded legacy account is not a sign-up."""
    user_id, _ = await member(db_engine)
    await sql(
        db_engine,
        "UPDATE users SET legacy_bubble_id = :b WHERE id = :u",
        b=f"b-{user_id}",
        u=user_id,
    )

    assert not (await facts_of(db_engine, user_id)).lifecycle
