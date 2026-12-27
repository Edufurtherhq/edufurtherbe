"""The one-off fill of degree levels the new app's forms left out (decision 395)."""

from __future__ import annotations

import datetime as dt
from uuid import UUID

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from tests.integration.factories import add_education

from app.infra.db.degree_levels import LevelBackfill, backfill_degree_levels
from app.infra.db.qualifications import top_qualification
from app.infra.db.triggers import timestamps_from_source
from conftest import add_user, execute_sql

pytestmark = [pytest.mark.db, pytest.mark.anyio]

EDITED = dt.datetime(2026, 12, 19, 19, 2, tzinfo=dt.UTC)


async def a_person(engine: AsyncEngine, tag: str) -> UUID:
    async with engine.begin() as conn:
        return await add_user(conn, f"{tag}.level@example.com")


async def level_of(engine: AsyncEngine, entry: UUID) -> str | None:
    async with engine.connect() as conn:
        slug: str | None = await conn.scalar(
            text(
                "SELECT l.slug FROM education_entries e "
                "LEFT JOIN degree_levels l ON l.id = e.degree_level_id WHERE e.id = :e"
            ),
            {"e": entry},
        )
    return slug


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


async def test_it_leaves_every_other_entry_alone(db_engine: AsyncEngine) -> None:
    user = await a_person(db_engine, "others")
    chosen = await add_education(db_engine, user, level="masters", abbreviation="PhD")
    unknown = await add_education(db_engine, user, level=None, abbreviation="M.Litt")
    unnamed = await add_education(db_engine, user, level=None)
    removed = await add_education(db_engine, user, level=None, abbreviation="BSc", deleted=True)
    legacy = await add_education(db_engine, user, level=None, abbreviation="BSc")
    await execute_sql(
        db_engine,
        "UPDATE education_entries SET legacy_bubble_id = 'legacy-level' WHERE id = :e",
        e=legacy,
    )

    result = await run(db_engine, apply=True)

    assert result == LevelBackfill(filled={}, unknown=("M.Litt",))
    assert await level_of(db_engine, chosen) == "masters"
    for untouched in (unknown, unnamed, removed, legacy):
        assert await level_of(db_engine, untouched) is None


async def test_it_keeps_the_date_the_person_last_edited(db_engine: AsyncEngine) -> None:
    user = await a_person(db_engine, "dated")
    entry = await add_education(db_engine, user, level=None, abbreviation="PhD")
    async with db_engine.begin() as conn, timestamps_from_source(conn, "education_entries"):
        await conn.execute(
            text("UPDATE education_entries SET updated_at = :t WHERE id = :e"),
            {"t": EDITED, "e": entry},
        )

    await run(db_engine, apply=True)

    async with db_engine.connect() as conn:
        updated = await conn.scalar(
            text("SELECT updated_at FROM education_entries WHERE id = :e"), {"e": entry}
        )
    assert await level_of(db_engine, entry) == "doctorate"
    assert updated == EDITED
