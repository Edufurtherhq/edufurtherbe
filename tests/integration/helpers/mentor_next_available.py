"""What `test_mentor_next_available.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.domain.availability import UtcInterval
from app.infra.db.next_available_store import refresh_next_available
from conftest import PLATFORM_WINDOW

URL = "/api/v1/mentors"


MAX_AGE = dt.timedelta(minutes=5)


class FakeCalendar:
    """A `FreeBusyReader` that reports fixed busy intervals and counts its calls.

    `during` runs inside the call — the only point in a refresh where the test
    can make a change land *after* the refresh read the row and *before* it
    wrote its answer.
    """

    def __init__(
        self,
        busy: tuple[UtcInterval, ...] = (),
        during: Callable[[], Awaitable[None]] | None = None,
        fails_for: UUID | None = None,
    ) -> None:
        self.busy_intervals = busy
        self.during = during
        self.fails_for = fails_for
        self.calls = 0

    async def busy(
        self, session: AsyncSession, user_id: UUID, start: dt.datetime, end: dt.datetime
    ) -> tuple[UtcInterval, ...]:
        del session, start, end
        self.calls += 1
        if user_id == self.fails_for:
            raise RuntimeError("calendar unreachable")
        if self.during is not None:
            await self.during()
        return self.busy_intervals


async def refresh(
    engine: AsyncEngine,
    *,
    now: dt.datetime | None = None,
    calendar: Any = None,
    dry_run: bool = False,
) -> dict[str, int]:
    async with AsyncSession(engine) as session:
        return await refresh_next_available(
            session,
            now=now or dt.datetime.now(dt.UTC),
            max_age=MAX_AGE,
            reader=calendar or FakeCalendar(),
            window=PLATFORM_WINDOW,
            dry_run=dry_run,
        )


async def card(client: httpx.AsyncClient, mentor: UUID) -> dict[str, Any]:
    body = (await client.get(URL)).json()
    return next(row for row in body["data"] if row["id"] == str(mentor))
