"""Publishing upcoming sessions' reminders again (2026-12-03): QStash's free
plan refused every message more than 7 days ahead, so bookings confirmed
further out lost their later reminders. The script republishes each upcoming
confirmed session's reminders that are still ahead.

The database is shared with other suites, so each test asserts about the
sessions it made rather than the whole list.
"""

from __future__ import annotations

import datetime as dt
from uuid import UUID, uuid4

import pytest
from scripts.reschedule_session_reminders import run
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from tests.integration.factories import add_session, make_public_mentor
from tests.integration.scheduler_fakes import FakeScheduler

from app.infra.db.session_writer import upcoming_confirmed

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

CALLBACK = "https://api.example.test/api/v1/callbacks/reminders"
NOW = dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.UTC)


async def a_session(engine: AsyncEngine, *, status: str, starts_at: dt.datetime) -> UUID:
    mentor = await make_public_mentor(engine, f"remind-{uuid4().hex[:8]}")
    return await add_session(
        engine, mentor, status=status, starts_at=starts_at, attendance="pending"
    )


async def listed(engine: AsyncEngine) -> set[UUID]:
    async with async_sessionmaker(engine)() as session:
        return {session_id for session_id, _ in await upcoming_confirmed(session, now=NOW)}


async def test_only_upcoming_confirmed_sessions_are_listed(db_engine: AsyncEngine) -> None:
    ahead = await a_session(db_engine, status="confirmed", starts_at=NOW + dt.timedelta(days=2))
    past = await a_session(db_engine, status="confirmed", starts_at=NOW - dt.timedelta(hours=1))
    cancelled = await a_session(db_engine, status="cancelled", starts_at=NOW + dt.timedelta(days=2))
    pending = await a_session(
        db_engine, status="pending_mentor_approval", starts_at=NOW + dt.timedelta(days=2)
    )

    found = await listed(db_engine)

    assert ahead in found
    assert not {past, cancelled, pending} & found


async def test_a_dry_run_lists_the_session_and_publishes_nothing(
    db_engine: AsyncEngine, capsys: pytest.CaptureFixture[str]
) -> None:
    ahead = await a_session(db_engine, status="confirmed", starts_at=NOW + dt.timedelta(days=2))
    scheduler = FakeScheduler()

    code = await run(
        apply=False, engine=db_engine, scheduler=scheduler, callback_url=CALLBACK, now=NOW
    )

    assert code == 0
    assert f"{ahead}  s24,s1,s30,s5" in capsys.readouterr().out
    assert scheduler.published == []


async def test_apply_publishes_each_reminder_still_ahead_to_the_reminder_callback(
    db_engine: AsyncEngine,
) -> None:
    """A session two days out gets all four; one starting in 40 minutes only
    the 30- and 5-minute ones, as a confirmation would schedule."""
    far = await a_session(db_engine, status="confirmed", starts_at=NOW + dt.timedelta(days=2))
    near = await a_session(db_engine, status="confirmed", starts_at=NOW + dt.timedelta(minutes=40))
    scheduler = FakeScheduler()

    code = await run(
        apply=True, engine=db_engine, scheduler=scheduler, callback_url=CALLBACK, now=NOW
    )

    assert code == 0
    assert {m["url"] for m in scheduler.published} == {CALLBACK}
    mine = sorted(
        (m["body"]["session_id"], m["body"]["kind"])
        for m in scheduler.published
        if m["body"]["session_id"] in {str(far), str(near)}
    )
    assert mine == sorted(
        [(str(far), k) for k in ("s24", "s1", "s30", "s5")]
        + [(str(near), k) for k in ("s30", "s5")]
    )


async def test_a_scheduler_that_refuses_exits_nonzero(db_engine: AsyncEngine) -> None:
    await a_session(db_engine, status="confirmed", starts_at=NOW + dt.timedelta(days=2))

    code = await run(
        apply=True,
        engine=db_engine,
        scheduler=FakeScheduler(fails=True),
        callback_url=CALLBACK,
        now=NOW,
    )

    assert code == 1
