"""Stand-ins for the room provider and the calendar, shared by the meeting,
door and presence suites. One copy each (non-negotiable #8); the `door`
fixture that wires them lives in this directory's `conftest.py`.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from tests.integration.helpers.qstash import BASE

from app.infra.clients.meetings import (
    CalendarAccessRevokedError,
    CalendarEvent,
    MeetingRoom,
    VenueUnavailableError,
)
from app.infra.db.session_writer import REMINDER_CALLBACK_PATH, FollowUps


@dataclass
class FakeRooms:
    """Records what it was asked to make."""

    #: Set to make `create` fail the way Daily can, after recording the call.
    refuses_create: bool = False
    calls: list[dict[str, Any]] = field(default_factory=list)

    def create(self, *, name: str, opens_at: dt.datetime, closes_at: dt.datetime) -> MeetingRoom:
        self.calls.append({"name": name, "opens_at": opens_at, "closes_at": closes_at})
        if self.refuses_create:
            raise VenueUnavailableError("daily is down")
        return MeetingRoom(url="https://ef.daily.co/room", external_id="room-1")


#: The link the fake calendar's Meet comes back with.
FAKE_MEET = "https://meet.google.com/abc-defg-hij"


@dataclass
class FakeCalendar:
    """Records the events it was asked for, and every Meet patched onto one."""

    #: Set to make `add_conference` fail the way Google can.
    refuses: bool = False
    #: Set to make `create_event` fail the way Google can.
    refuses_create: bool = False
    #: Makes `cancel_event` fail the way Google can: `True` for every event,
    #: or the ids it refuses.
    refuses_cancel: bool | frozenset[str] = False
    #: Makes `cancel_event` fail as a dead platform grant does.
    revoked: bool = False
    calls: list[dict[str, Any]] = field(default_factory=list)
    conferences: list[dict[str, Any]] = field(default_factory=list)
    #: Every event asked to be removed, refused or not.
    asked_to_cancel: list[str] = field(default_factory=list)
    #: The events actually removed.
    cancelled: list[str] = field(default_factory=list)

    def create_event(
        self,
        *,
        organiser_id: str,
        attendee_emails: Sequence[str],
        starts_at: dt.datetime,
        duration_minutes: int,
        summary: str,
        join_url: str | None,
    ) -> CalendarEvent:
        """The real adapter's signature, exactly: an argument it no longer takes
        fails here, where a `**kwargs` would have swallowed it."""
        self.calls.append(
            {
                "organiser_id": organiser_id,
                "attendee_emails": attendee_emails,
                "starts_at": starts_at,
                "duration_minutes": duration_minutes,
                "summary": summary,
                "join_url": join_url,
            }
        )
        if self.refuses_create:
            raise VenueUnavailableError("google refused the event")
        return CalendarEvent(external_id="event-1")

    def cancel_event(self, external_id: str) -> None:
        self.asked_to_cancel.append(external_id)
        if self.revoked:
            raise CalendarAccessRevokedError("invalid_grant")
        if self.refuses_cancel is True or (
            isinstance(self.refuses_cancel, frozenset) and external_id in self.refuses_cancel
        ):
            raise VenueUnavailableError("google is down")
        self.cancelled.append(external_id)

    def add_conference(self, external_id: str, *, request_id: str) -> str:
        self.conferences.append({"external_id": external_id, "request_id": request_id})
        if self.refuses:
            raise VenueUnavailableError("google refused the conference")
        return FAKE_MEET


@dataclass
class FakeDoor(FakeRooms):
    """A room provider that also mints tokens, recording what it was asked."""

    tokens: list[dict[str, Any]] = field(default_factory=list)

    def token_for(self, **kwargs: Any) -> str:
        self.tokens.append(kwargs)
        return "minted-token"


def fake_follow_ups(rooms: Any, calendar: Any, scheduler: Any) -> FollowUps:
    """What a setup uses, on fakes: an address to call back to and to link."""
    return FollowUps(
        rooms=rooms,
        calendar=calendar,
        scheduler=scheduler,
        callback_url=f"{BASE}{REMINDER_CALLBACK_PATH}",
        app_base_url="https://app.example.test",
    )
