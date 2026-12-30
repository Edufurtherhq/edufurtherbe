"""A public form is kept 90 or 180 days by its kind, then deleted (PRD 36)."""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.helpers.retention_job import run_retention_job

from app.domain.enums import SiteRequestKind
from app.domain.site_requests import KEPT_DAYS
from conftest import execute_sql

pytestmark = [pytest.mark.db, pytest.mark.anyio]


async def left(engine: AsyncEngine) -> set[str]:
    async with engine.connect() as conn:
        return set((await conn.scalars(text("SELECT contact_email FROM site_requests"))).all())


async def aged(engine: AsyncEngine) -> set[str]:
    """A form of every kind an hour inside its time and one an hour past it;
    who sent those that stay."""
    await execute_sql(engine, "DELETE FROM site_requests")
    for kind, days in KEPT_DAYS.items():
        for name, hours in (("stays", days * 24 - 1), ("goes", days * 24 + 1)):
            await execute_sql(
                engine,
                "INSERT INTO site_requests (kind, payload, contact_email, created_at) "
                "VALUES (:kind, '{}', :email, now() - make_interval(hours => :hours))",
                kind=kind,
                email=f"{kind}-{name}@example.test",
                hours=hours,
            )
    return {f"{kind}-stays@example.test" for kind in KEPT_DAYS}


def test_a_nominee_s_details_are_kept_the_shortest() -> None:
    assert KEPT_DAYS == {
        SiteRequestKind.PARTNER: 180,
        SiteRequestKind.NOMINATION: 90,
        SiteRequestKind.PAID_INTEREST: 180,
    }
    assert set(KEPT_DAYS) == set(SiteRequestKind)


async def test_the_daily_job_deletes_each_form_past_its_time(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    stays = await aged(db_engine)

    counts = await run_retention_job(db_engine, monkeypatch)

    assert counts["site_requests_deleted"] == len(SiteRequestKind)
    assert await left(db_engine) == stays
    again = await run_retention_job(db_engine, monkeypatch)
    assert again["site_requests_deleted"] == 0


async def test_a_dry_run_counts_them_and_deletes_nothing(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    await aged(db_engine)
    before = await left(db_engine)

    counts = await run_retention_job(db_engine, monkeypatch, dry_run=True)

    assert counts["site_requests_deleted"] == len(SiteRequestKind)
    assert await left(db_engine) == before
