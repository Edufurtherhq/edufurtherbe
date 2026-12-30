"""The one-off fill of degree levels the new app's forms left out (decision 395)."""

from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import UUID

import pytest
from scripts import backfill_degree_levels as backfill_script
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from tests.integration.factories import a_person, add_education, set_updated_at

from app.infra.db.degree_levels import LevelBackfill, backfill_degree_levels
from app.infra.db.qualifications import top_qualification
from app.infra.db.triggers import LIVE_LOCK_TIMEOUT, timestamps_kept_live
from app.infra.etl.cli import EXIT_OK
from conftest import execute_sql, scalar

pytestmark = [pytest.mark.db, pytest.mark.anyio]

EDITED = dt.datetime(2026, 12, 19, 19, 2, tzinfo=dt.UTC)


async def level_of(engine: AsyncEngine, entry: UUID) -> Any:
    return await scalar(
        engine,
        "SELECT l.slug FROM education_entries e "
        "LEFT JOIN degree_levels l ON l.id = e.degree_level_id WHERE e.id = :e",
        e=entry,
    )


async def leading_course(engine: AsyncEngine, user: UUID) -> str | None:
    async with engine.connect() as conn:
        course: str | None = await conn.scalar(select(top_qualification(user).c.study_course))
    return course


async def run(engine: AsyncEngine, *, apply: bool) -> LevelBackfill:
    async with AsyncSession(engine) as session:
        result = await backfill_degree_levels(session, apply=apply)
        await session.commit()
    return result


async def test_it_fills_a_missing_level_and_the_card_leads_with_it(db_engine: AsyncEngine) -> None:
    user = await a_person(db_engine, "phd")
    await add_education(
        db_engine, user, level="bachelors", abbreviation="B.Sc", course="Microbiology"
    )
    phd = await add_education(
        db_engine, user, level=None, abbreviation="PhD", course="Biology education"
    )
    assert await leading_course(db_engine, user) == "Microbiology"

    result = await run(db_engine, apply=True)

    assert result.filled == {"Ph.D": 1}
    assert await level_of(db_engine, phd) == "doctorate"
    assert await leading_course(db_engine, user) == "Biology education"
    assert (await run(db_engine, apply=True)).filled == {}, "a second run finds nothing"


async def test_a_dry_run_counts_and_writes_nothing(db_engine: AsyncEngine) -> None:
    user = await a_person(db_engine, "dry")
    entry = await add_education(db_engine, user, level=None, abbreviation="BSc")

    result = await run(db_engine, apply=False)

    assert result.filled == {"Bachelor's": 1}
    assert await level_of(db_engine, entry) is None


async def test_an_imported_entry_is_filled_like_any_other(db_engine: AsyncEngine) -> None:
    """Its owner chose "BSc" in this app after the import, and saved no level."""
    user = await a_person(db_engine, "imported")
    imported = await add_education(db_engine, user, level=None, abbreviation="BSc")
    await execute_sql(
        db_engine,
        "UPDATE education_entries SET legacy_bubble_id = 'legacy-level' WHERE id = :e",
        e=imported,
    )

    assert (await run(db_engine, apply=True)).filled == {"Bachelor's": 1}
    assert await level_of(db_engine, imported) == "bachelors"


async def test_it_leaves_every_other_entry_alone(db_engine: AsyncEngine) -> None:
    user = await a_person(db_engine, "others")
    chosen = await add_education(db_engine, user, level="masters", abbreviation="PhD")
    unknown = await add_education(db_engine, user, level=None, abbreviation="M.Litt")
    unnamed = await add_education(db_engine, user, level=None)
    removed = await add_education(db_engine, user, level=None, abbreviation="BSc", deleted=True)

    result = await run(db_engine, apply=True)

    assert result == LevelBackfill(filled={}, unknown=("M.Litt",))
    assert await level_of(db_engine, chosen) == "masters"
    for untouched in (unknown, unnamed, removed):
        assert await level_of(db_engine, untouched) is None


async def test_it_keeps_the_date_the_person_last_edited(db_engine: AsyncEngine) -> None:
    user = await a_person(db_engine, "dated")
    entry = await add_education(db_engine, user, level=None, abbreviation="PhD")
    async with db_engine.begin() as conn:
        await set_updated_at(conn, "education_entries", entry, EDITED)

    await run(db_engine, apply=True)

    assert await level_of(db_engine, entry) == "doctorate"
    updated = "SELECT updated_at FROM education_entries WHERE id = :e"
    assert await scalar(db_engine, updated, e=entry) == EDITED


async def test_the_script_writes_only_with_apply(
    db_engine: AsyncEngine, capsys: pytest.CaptureFixture[str]
) -> None:
    user = await a_person(db_engine, "script")
    entry = await add_education(db_engine, user, level=None, abbreviation="PhD")

    assert await backfill_script.run(apply=False, engine=db_engine) == EXIT_OK
    assert await level_of(db_engine, entry) is None
    assert "dry run: nothing written" in capsys.readouterr().out

    assert await backfill_script.run(apply=True, engine=db_engine) == EXIT_OK
    assert await level_of(db_engine, entry) == "doctorate"
    assert "written" in capsys.readouterr().out.splitlines()


async def test_the_hold_gives_up_rather_than_queue_live_traffic(db_engine: AsyncEngine) -> None:
    async with db_engine.begin() as conn, timestamps_kept_live(conn, "education_entries"):
        assert await conn.scalar(text("SHOW lock_timeout")) == LIVE_LOCK_TIMEOUT
