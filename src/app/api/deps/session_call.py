"""The embedded call page's endpoints (decision 393): a token for daily-js, and
the page's report of what happened."""

from __future__ import annotations

import datetime as dt
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request

from app.api.deps.core import CurrentUserDep, SessionDep, within_keyed_window
from app.api.deps.sessions import CallGraceDep, JoinLeadDep, mint_call_token, with_way_in
from app.api.schemas.session_call import CallReportWrite, CallTokenRead
from app.core.errors import NotDailyError, UpstreamError
from app.domain.attendance import presence_decides
from app.domain.enums import MeetingProvider
from app.infra.clients.meetings import VenueUnavailableError
from app.infra.db.session_writer import clear_camera_report, entry_row, report_call

__all__ = ["CallReportedDep", "CallTokenDep"]


def _within_rate(request: Request, kind: str, user_id: object) -> None:
    """At most `CALL_PAGE_REQUESTS_PER_WINDOW` a minute per person, per endpoint: a
    token costs a call to Daily, so a page stuck retrying must not spend the
    platform's Daily budget."""
    within_keyed_window(
        request.app.state.call_page_windows,
        (kind, user_id),
        "too many requests from the call page; try again later",
    )


async def call_token(
    session_id: UUID,
    user: CurrentUserDep,
    session: SessionDep,
    request: Request,
    lead: JoinLeadDep,
    grace: CallGraceDep,
) -> CallTokenRead:
    """A token for the caller's Daily room. **Records and counts nothing**; a
    new attempt only clears the caller's own camera report (`clear_camera_report`).

    The door's checks (`entry_row`: a party, the door window, no late
    first-timer), then a Daily session, else `NotDailyError`. A missing room is
    made first, or `UpstreamError`. The write is committed before Daily is
    asked, so no transaction waits on it.
    """
    _within_rate(request, "token", user["id"])
    row = await entry_row(
        session,
        session_id,
        user["id"],
        now=dt.datetime.now(dt.UTC),
        opens_before=lead,
        closes_after=grace,
    )
    if row["meeting_provider"] == MeetingProvider.DAILY:
        row = await with_way_in(request, session, session_id, row)
        if not row["meeting_url"]:
            raise UpstreamError("this session's video room could not be made")
    if not presence_decides(row["meeting_provider"], has_room=bool(row["external_room_id"])):
        raise NotDailyError("this session is not a video call; use its own way in")
    await clear_camera_report(session, session_id, user["id"])
    await session.commit()
    try:
        token, expires_at = await mint_call_token(request, session_id, row, user)
    except (VenueUnavailableError, NotImplementedError) as exc:
        raise UpstreamError("Daily could not issue a token for this call") from exc
    return CallTokenRead(
        room_url=str(row["meeting_url"]), meeting_token=token, expires_at=expires_at
    )


async def call_reported(
    session_id: UUID,
    body: CallReportWrite,
    user: CurrentUserDep,
    session: SessionDep,
    request: Request,
    lead: JoinLeadDep,
) -> None:
    """Record the caller's report on their own row."""
    _within_rate(request, "report", user["id"])
    await report_call(
        session,
        session_id,
        user["id"],
        outcome=body.outcome,
        problem=body.type,
        now=dt.datetime.now(dt.UTC),
        opens_before=lead,
    )
    await session.commit()


CallTokenDep = Annotated[CallTokenRead, Depends(call_token)]
CallReportedDep = Annotated[None, Depends(call_reported)]
