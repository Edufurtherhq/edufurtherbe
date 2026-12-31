"""The connection budget (ADR 0005): a full pool answers `503` soon, and the
jobs' share is theirs alone, however many run at once."""

from __future__ import annotations

import asyncio
import datetime as dt
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.helpers.api_freebusy import KEY, FakeGoogle, connect_calendar
from tests.integration.helpers.api_preview_swap import assert_read_only, live_preview, previewing
from tests.integration.helpers.api_slots import make_mentor

from app.core.config import Settings
from app.domain.availability import UtcInterval
from app.infra.clients.meetings import CalendarAccessRevokedError
from app.infra.db.calendar_store import MentorFreeBusy
from app.infra.db.engine import (
    PoolLimits,
    create_database_engine,
    create_session_factory,
    job_pool,
    web_pool,
)
from app.infra.jobs.runner import RuntimeJobs
from conftest import build_api_app, client_for, settings_on

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

#: One connection and no more: a request that needs a second cannot finish.
ONE = PoolLimits(size=1, overflow=0, wait_seconds=1)

LEVELS = "/api/v1/catalog/degree-levels"


@asynccontextmanager
async def engine_on(database: str, pool: PoolLimits) -> AsyncIterator[AsyncEngine]:
    engine = create_database_engine(settings_on(database), pool=pool)
    try:
        yield engine
    finally:
        await engine.dispose()


@asynccontextmanager
async def client_on(engine: AsyncEngine) -> AsyncIterator[httpx.AsyncClient]:
    async with client_for(build_api_app(engine, None, Settings(_env_file=None))) as client:
        yield client


def most_open(engine: AsyncEngine) -> list[int]:
    """The number of open connections after each one opened."""
    now: set[int] = set()
    counts: list[int] = []

    @event.listens_for(engine.sync_engine, "connect")
    def opened(_connection: object, record: object) -> None:
        now.add(id(record))
        counts.append(len(now))

    @event.listens_for(engine.sync_engine, "close")
    def closed(_connection: object, record: object) -> None:
        now.discard(id(record))

    return counts


async def test_a_full_pool_answers_503_soon_and_recovers(migrated_database: str) -> None:
    async with engine_on(migrated_database, ONE) as engine, client_on(engine) as client:
        async with engine.connect():
            started = time.monotonic()
            refused = await client.get(LEVELS)
            waited = time.monotonic() - started
        after = await client.get(LEVELS)

    assert refused.status_code == 503, refused.text
    assert refused.headers["content-type"].startswith("application/problem+json")
    assert refused.headers["retry-after"] == "5"
    assert refused.json()["type"] == "/problems/service-busy"
    # Nothing about the pool, which is the operator's to know.
    assert "pool" not in refused.text.lower()
    assert 0.9 <= waited < 4
    assert after.status_code == 200


async def test_a_job_using_its_whole_share_does_not_hold_up_a_request(
    migrated_database: str,
) -> None:
    settings = settings_on(migrated_database)
    async with (
        engine_on(migrated_database, ONE) as jobs,
        engine_on(migrated_database, web_pool(settings)) as web,
        client_on(web) as client,
        jobs.connect(),
    ):
        response = await asyncio.wait_for(client.get(LEVELS), timeout=5)

    assert response.status_code == 200


async def test_overlapping_jobs_stay_inside_the_one_share(migrated_database: str) -> None:
    """Six deliveries at once, more than the share: each still finishes, and the
    engine is left open for the next."""
    settings = settings_on(migrated_database)
    share = job_pool(settings)
    async with engine_on(migrated_database, share) as engine:
        counts = most_open(engine)
        runs = [
            RuntimeJobs(settings, engine=engine).run(name)
            for name in ("expire-credits", "credit-reminders", "refresh-next-available") * 2
        ]
        results = await asyncio.wait_for(asyncio.gather(*runs), timeout=60)

        # Nothing was due on an empty database; a job that failed would have raised.
        assert {result.status for result in results} == {"no-op"}
        assert 1 < max(counts) <= share.size + share.overflow
        # Still the same pool, with its connections kept: a dispose empties it.
        assert engine.pool.checkedin() == share.size  # type: ignore[attr-defined]


async def test_a_preview_needs_one_connection_not_two(
    migrated_database: str,
) -> None:
    """It records itself in a transaction of its own. Holding the request's
    connection meanwhile let eight previews at once stop every request."""
    async with engine_on(migrated_database, ONE) as engine:
        settings = Settings(_env_file=None, preview_as_user_enabled=True)
        async with client_for(build_api_app(engine, None, settings)) as client:
            admin, user, preview = await live_preview(client, engine)
            shown = await client.get("/api/v1/me", headers=previewing(admin, preview))
            refused = await client.delete("/api/v1/me", headers=previewing(admin, preview))

    assert shown.status_code == 200, shown.text
    assert shown.json()["id"] == str(user)
    assert_read_only(refused)


async def test_google_is_asked_outside_the_callers_transaction(migrated_database: str) -> None:
    """Its connection goes back to the pool while Google answers."""
    held: list[bool] = []
    async with engine_on(migrated_database, ONE) as engine:
        mentor, _ = await make_mentor(engine, "asked-outside")
        await connect_calendar(engine, mentor)
        async with create_session_factory(engine)() as session:

            def ask(**_: Any) -> tuple[UtcInterval, ...]:
                held.append(session.in_transaction())
                return ()

            reader = MentorFreeBusy(
                client_id="cid",
                client_secret="gcs",  # noqa: S106
                key=KEY,
                reader=ask,
            )
            now = dt.datetime.now(dt.UTC)
            await reader.busy(session, mentor, now, now + dt.timedelta(hours=1))

    assert held == [False]


async def test_a_dead_calendar_grant_is_recorded_on_the_callers_own_connection(
    migrated_database: str,
) -> None:
    """A second one, while the caller held the first, is what a full pool refuses."""
    google = FakeGoogle(raises=CalendarAccessRevokedError("the grant was revoked"))
    async with engine_on(migrated_database, ONE) as engine:
        mentor, _ = await make_mentor(engine, "full-pool")
        await connect_calendar(engine, mentor)
        factory = create_session_factory(engine)
        reader = MentorFreeBusy(
            client_id="cid",
            client_secret="gcs",  # noqa: S106
            key=KEY,
            reader=google,
        )
        async with factory() as session:
            now = dt.datetime.now(dt.UTC)
            busy = await reader.busy(session, mentor, now, now + dt.timedelta(hours=1))
            status = await session.scalar(
                text("SELECT status FROM calendar_connections WHERE user_id = :u"), {"u": mentor}
            )

    assert busy == ()
    assert len(google.calls) == 1
    assert status == "error"
