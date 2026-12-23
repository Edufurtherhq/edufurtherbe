"""The per-person rate limit counted on the database clock (`refuse_over_window`).

Rows are written and checked in one transaction, so `now()` is one instant and
a row placed exactly at the window's edge is exactly there.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from tests.integration.helpers.api_booking import a_mentee

from app.core.errors import RateLimitedError
from app.domain.enums import WritingAssistField
from app.domain.writing_assist import DAILY_WINDOW
from app.infra.db.models.writing_assist import WritingAssistRequest
from app.infra.db.per_user_cap import refuse_over_window

pytestmark = [pytest.mark.db, pytest.mark.anyio]

FIELD = WritingAssistField.MENTEE_BIO
LIMIT = 3


@asynccontextmanager
async def one_transaction(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    async with AsyncSession(engine) as opened, opened.begin():
        yield opened


async def made(session: AsyncSession, user: UUID, *ages: dt.timedelta) -> None:
    """One call row for `user` per age, that long before the transaction's now."""
    for age in ages:
        await session.execute(
            text(
                "INSERT INTO writing_assist_requests (user_id, field, created_at) "
                "VALUES (:u, :f, now() - CAST(:age AS interval))"
            ),
            {"u": user, "f": FIELD.value, "age": age},
        )


async def check(session: AsyncSession, user: UUID, limit: int = LIMIT) -> None:
    await refuse_over_window(
        session,
        scope=(WritingAssistRequest.user_id == user, WritingAssistRequest.field == FIELD),
        created_at=WritingAssistRequest.created_at,
        window=DAILY_WINDOW,
        limit=limit,
        refusal="slow down",
    )


async def test_one_under_the_limit_passes_and_at_it_is_refused(db_engine: AsyncEngine) -> None:
    user, _ = await a_mentee(db_engine, "window-at")
    async with one_transaction(db_engine) as session:
        hour = dt.timedelta(hours=1)
        await made(session, user, 3 * hour, 2 * hour)
        await check(session, user)  # two of three: the third is allowed

        await made(session, user, hour)
        with pytest.raises(RateLimitedError) as refused:
            await check(session, user)

        assert str(refused.value) == "slow down"
        # The oldest (3h) leaves the 24-hour window in 21 hours.
        assert refused.value.retry_after_seconds == 21 * 3600


async def test_a_row_exactly_one_window_old_has_left_it(db_engine: AsyncEngine) -> None:
    user, _ = await a_mentee(db_engine, "window-edge")
    async with one_transaction(db_engine) as session:
        await made(session, user, DAILY_WINDOW, dt.timedelta(0), dt.timedelta(0))
        await check(session, user)  # the edge row is out: two in the window

        await made(session, user, DAILY_WINDOW - dt.timedelta(seconds=1))
        with pytest.raises(RateLimitedError) as refused:
            await check(session, user)

        assert refused.value.retry_after_seconds == 1


async def test_over_the_limit_waits_for_enough_rows_to_leave(db_engine: AsyncEngine) -> None:
    """Four rows against a limit of two free a slot when the third oldest
    leaves, not the oldest."""
    user, _ = await a_mentee(db_engine, "window-over")
    async with one_transaction(db_engine) as session:
        await made(session, user, *(dt.timedelta(hours=h) for h in (20, 10, 4, 1)))

        with pytest.raises(RateLimitedError) as refused:
            await check(session, user, limit=2)

        assert refused.value.retry_after_seconds == 20 * 3600


async def test_one_persons_rows_never_count_against_another(db_engine: AsyncEngine) -> None:
    first, _ = await a_mentee(db_engine, "window-first")
    second, _ = await a_mentee(db_engine, "window-second")
    async with one_transaction(db_engine) as session:
        await made(session, first, *(dt.timedelta(minutes=m) for m in (1, 2, 3)))

        with pytest.raises(RateLimitedError):
            await check(session, first)
        await check(session, second)
