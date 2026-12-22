"""What `test_measured_minutes.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from tests.off_the_loop import guarded

from app.infra.clients.daily_presence import Sighting, Stay
from app.infra.clients.meetings import DailyRooms
from app.infra.db.session_writer import measure_minutes


class StayRecords:
    """Daily's records of finished meetings, faked: each room's stays, or a failure."""

    def __init__(
        self, stays: dict[str, list[Stay]] | None = None, *, error: Exception | None = None
    ):
        self.stays_by_room = stays or {}
        self.error = error
        self.asked: list[str] = []

    def stays(self, room: str) -> list[Stay]:
        self.asked.append(room)
        if self.error is not None:
            raise self.error
        return self.stays_by_room.get(room, [])

    def sightings(self, room: str) -> list[Sighting]:
        """The presence check's read, for a job run: these sessions are already
        settled, so it is never asked."""
        raise AssertionError(f"no presence read expected for {room}")


def stays(venue: dict[str, Any], mentor: tuple[int, int], mentee: tuple[int, int]) -> list[Stay]:
    """Each party's stay as minutes from the session's start."""
    start = venue["starts_at"]

    def one(user: Any, span: tuple[int, int]) -> Stay:
        return Stay(
            str(user),
            start + dt.timedelta(minutes=span[0]),
            start + dt.timedelta(minutes=span[1]),
        )

    return [one(venue["mentor_id"], mentor), one(venue["mentee_id"], mentee)]


async def measure(
    engine: AsyncEngine, records: StayRecords | DailyRooms, *, budget: dt.timedelta | None = None
) -> int:
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        kwargs = {} if budget is None else {"budget": budget}
        measured = await measure_minutes(
            session,
            now=dt.datetime.now(dt.UTC),
            rooms=guarded("meeting_rooms", records),
            **kwargs,
        )
        await session.commit()
    return measured


async def measured_of(engine: AsyncEngine, session_id: str) -> int | None:
    async with engine.connect() as conn:
        value: int | None = (
            await conn.execute(
                text("SELECT measured_minutes FROM sessions WHERE id = :i"), {"i": session_id}
            )
        ).scalar_one()
    return value
