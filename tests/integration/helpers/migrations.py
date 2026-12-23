"""What `test_migrations.py` shares with other test modules."""

import asyncio
from collections.abc import Callable
from typing import Any

import asyncpg
from alembic.config import Config

ConfigFactory = Callable[[str], Config]


#: `migrate_to(url, revision)`, the conftest fixture: an empty database replaced
#: by a copy of the chain at `revision`, built once per worker.
MigrateTo = Callable[[str, str], None]


def scalar(url: str, sql: str) -> Any:
    async def _run() -> Any:
        conn = await asyncpg.connect(url)
        try:
            return await conn.fetchval(sql)
        finally:
            await conn.close()

    return asyncio.run(_run())


def execute(url: str, sql: str) -> None:
    """Mirrors `scalar`, for statements that return nothing."""

    async def _run() -> None:
        conn = await asyncpg.connect(url)
        try:
            await conn.execute(sql)
        finally:
            await conn.close()

    asyncio.run(_run())


#: A mentor with one offering, as the precedent above builds one; the caller
#: formats in the email, name, stage and label as SQL literals.
MENTOR_WITH_OFFERING = """
    WITH u AS (
        INSERT INTO users (email, auth_id, first_name, primary_role, timezone)
        VALUES ('{email}', gen_random_uuid(), 'Probe', 'mentor', 'UTC')
        RETURNING id
    ), p AS (
        INSERT INTO mentor_profiles (user_id, headline) SELECT id, 'P' FROM u
        RETURNING user_id
    )
    INSERT INTO session_types (mentor_user_id, name, application_stage, custom_stage_label)
    SELECT user_id, '{name}', {stage}, {label} FROM p
"""
