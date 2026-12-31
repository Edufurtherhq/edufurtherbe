"""Postgres cancels what runs or waits too long, on every pooled connection."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import Settings
from app.infra.db.engine import (
    apply_on_connect,
    create_database_engine,
    database_engine,
    job_pool,
    to_async_dsn,
    web_pool,
)
from conftest import settings_on

pytestmark = [pytest.mark.db, pytest.mark.asyncio]


async def test_a_statement_over_the_timeout_is_cancelled_by_the_server(
    migrated_database: str,
) -> None:
    engine = create_database_engine(
        Settings(
            _env_file=None,
            database_url=SecretStr(migrated_database),
            database_statement_timeout_seconds=1,
        )
    )
    try:
        async with engine.connect() as conn:
            assert (await conn.execute(text("SHOW statement_timeout"))).scalar() == "1s"
            with pytest.raises(DBAPIError, match="statement timeout"):
                await conn.execute(text("SELECT pg_sleep(3)"))
        # The cancelled connection went back to the pool and still works.
        async with engine.connect() as conn:
            assert (await conn.execute(text("SELECT 1"))).scalar() == 1
    finally:
        await engine.dispose()


async def test_batch_work_outlives_the_request_path_timeout(migrated_database: str) -> None:
    """A loader or backfill opts out: no ``SET``, so the server's own default holds."""
    configured = Settings(
        _env_file=None,
        database_url=SecretStr(migrated_database),
        database_statement_timeout_seconds=1,
    )
    async with (
        database_engine(configured, statement_timeout=None) as engine,
        engine.connect() as conn,
    ):
        assert (await conn.execute(text("SHOW statement_timeout"))).scalar() == "0"
        assert (await conn.execute(text("SELECT pg_sleep(1.5), 1"))).one()[1] == 1


async def test_a_statement_inside_the_timeout_completes(migrated_database: str) -> None:
    engine = create_database_engine(settings_on(migrated_database))
    try:
        async with engine.connect() as conn:
            assert (await conn.execute(text("SHOW statement_timeout"))).scalar() == "1min"
            assert (await conn.execute(text("SELECT pg_sleep(0.1), 1"))).one()[1] == 1
    finally:
        await engine.dispose()


async def test_a_transaction_a_request_leaves_idle_is_ended(migrated_database: str) -> None:
    """And its connection is replaced, not handed to the next request."""
    share = replace(web_pool(settings_on(migrated_database)), idle_transaction_seconds=1)
    engine = create_database_engine(settings_on(migrated_database), pool=share)
    try:
        with pytest.raises(DBAPIError):
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
                await asyncio.sleep(1.5)
                await conn.execute(text("SELECT 1"))
        async with engine.connect() as conn:
            assert (await conn.execute(text("SELECT 1"))).scalar() == 1
    finally:
        await engine.dispose()


async def test_only_requests_have_an_idle_limit(migrated_database: str) -> None:
    """A job may pause between two vendor calls, and a loader between two files."""
    settings = settings_on(migrated_database)
    limits = []
    for pool in (web_pool(settings), job_pool(settings), None):
        engine = create_database_engine(settings, pool=pool)
        try:
            async with engine.connect() as conn:
                shown = await conn.execute(text("SHOW idle_in_transaction_session_timeout"))
                limits.append(shown.scalar())
        finally:
            await engine.dispose()

    assert limits == ["1min", "0", "0"]


async def test_a_parameter_set_on_connect_holds_across_transactions(
    migrated_database: str,
) -> None:
    """What migrations rely on for `lock_timeout`: session-level, so a commit
    inside the run does not drop it."""
    engine = create_async_engine(to_async_dsn(migrated_database), pool_size=1, max_overflow=0)
    apply_on_connect(engine, lock_timeout="7s")
    try:
        for _ in range(2):
            async with engine.begin() as conn:
                assert (await conn.execute(text("SHOW lock_timeout"))).scalar() == "7s"
    finally:
        await engine.dispose()
