"""What the suites about work done after a change is saved share (decisions 401, 402)."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import partial
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from tests.integration.helpers.api_notifications import queued
from tests.integration.helpers.qstash import BASE
from tests.integration.meeting_fakes import FakeCalendar, FakeDoor, fake_follow_ups
from tests.integration.scheduler_fakes import FakeScheduler

from app.infra.db.session_setups import drain_setups
from app.infra.db.session_writer import FollowUps, set_up_session
from app.infra.pacing import NO_DEADLINE, Deadline


@dataclass
class Vendors:
    rooms: FakeDoor = field(default_factory=FakeDoor)
    calendar: FakeCalendar = field(default_factory=FakeCalendar)
    scheduler: FakeScheduler = field(default_factory=FakeScheduler)

    def wire(self, client: httpx.AsyncClient) -> Vendors:
        state = client._transport.app.state  # type: ignore[attr-defined]
        state.settings = state.settings.model_copy(update={"public_base_url": BASE})
        state.meeting_rooms = self.rooms
        state.calendar = self.calendar
        state.scheduler = self.scheduler
        return self

    @property
    def follow_ups(self) -> FollowUps:
        return fake_follow_ups(self.rooms, self.calendar, self.scheduler)


async def setup_row(engine: AsyncEngine, session_id: str) -> tuple[str, int, str | None]:
    """The session's latest queued setup."""
    row = (await queued(engine, session_id, setups=True))[-1]
    return row["status"], row["attempts"], row["error_detail"]


async def retry(
    engine: AsyncEngine, session_id: str, vendors: Vendors, deadline: Deadline = NO_DEADLINE
) -> dict[str, int]:
    """The hourly sweep's step, for this session."""
    async with async_sessionmaker(engine)() as session:
        return await drain_setups(
            session,
            set_up=partial(set_up_session, follow_ups=vendors.follow_ups),
            entity_id=UUID(session_id),
            deadline=deadline,
        )
