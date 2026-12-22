"""The embedded call page's endpoints (decision 393)."""

from __future__ import annotations

from fastapi import APIRouter, Response, status

from app.api.deps.core import PRIVATE_NO_STORE
from app.api.deps.session_call import CallReportedDep, CallTokenDep
from app.api.routes.sessions import DOOR_RESPONSES
from app.api.schemas.session_call import CallTokenRead, problems_named
from app.domain.attendance import (
    CALL_PAGE_REQUESTS_PER_WINDOW,
    CALL_PAGE_WINDOW_SECONDS,
    COUNTED_CALL_PROBLEMS,
    IN_ROOM_CALL_PROBLEMS,
)
from app.domain.enums import CallProblem

__all__ = ["router"]

router = APIRouter(prefix="/api/v1", tags=["sessions"])

#: The call page's limit, in words, from the constants that enforce it.
_LIMIT = f"{CALL_PAGE_REQUESTS_PER_WINDOW} in {CALL_PAGE_WINDOW_SECONDS:g} seconds"

_PARTY: dict[int | str, dict[str, str]] = {
    status.HTTP_401_UNAUTHORIZED: DOOR_RESPONSES[status.HTTP_401_UNAUTHORIZED],
    status.HTTP_404_NOT_FOUND: DOOR_RESPONSES[status.HTTP_404_NOT_FOUND],
}

CALL_TOKEN_RESPONSES: dict[int | str, dict[str, str]] = {
    **_PARTY,
    status.HTTP_409_CONFLICT: {
        "description": (
            "No call to open now. `type` says why: `/problems/room-not-open` "
            "outside the span from `join_opens_at` to the door's close, or a "
            "session not agreed to or called off; `/problems/join-window-closed` "
            "after arrivals stopped for a party who never pressed Join in time; "
            "`/problems/not-daily` for a Meet or custom venue, or a session moved "
            "to Meet, whose way in is `/door`."
        )
    },
    status.HTTP_429_TOO_MANY_REQUESTS: {
        "description": f"More than {_LIMIT} tokens. `Retry-After` says when."
    },
    status.HTTP_502_BAD_GATEWAY: {"description": "Daily could not issue a token. Try again."},
}

CALL_REPORT_RESPONSES: dict[int | str, dict[str, str]] = {
    **_PARTY,
    status.HTTP_429_TOO_MANY_REQUESTS: {
        "description": f"More than {_LIMIT} reports. `Retry-After` says when."
    },
}


@router.post(
    "/sessions/{session_id}/call-token",
    summary="Get a token to open a session's video call",
    description=(
        "**For the embedded call page** (decision 393): the room and a meeting "
        "token for daily-js, which the page passes to `join`. **Records and "
        "counts nothing**: `/join` is the arrival, and this is asked on every "
        "attempt (first load, Try again, Rejoin).\n\n"
        "Open on the door's terms: from `join_opens_at` until the session's "
        "door closes, and after `join_closes_at` only for a party who pressed "
        "Join in time. The token is minted for you, never stored, and expires "
        "when the door closes; the mentor's carries owner rights. A new "
        "attempt clears your own blocked-camera report: report it again if it "
        "is still blocked. "
        f"At most {_LIMIT}. "
        "`Cache-Control: private, no-store`."
    ),
    response_model=CallTokenRead,
    responses=CALL_TOKEN_RESPONSES,
)
async def read_call_token(token: CallTokenDep, response: Response) -> CallTokenRead:
    response.headers["Cache-Control"] = PRIVATE_NO_STORE
    return token


@router.post(
    "/sessions/{session_id}/call-report",
    summary="Report what happened when the call page opened the call",
    description=(
        "**For the embedded call page** (decision 393). Fire and forget: "
        "`204` with no body. Written to your own participant row only.\n\n"
        f"**Counted by `type`**: {problems_named(COUNTED_CALL_PROBLEMS - IN_ROOM_CALL_PROBLEMS)} "
        "are entry trouble while you are not in the room, and "
        f"{problems_named(IN_ROOM_CALL_PROBLEMS)} (the browser blocked camera or "
        "microphone for this site) even while you are, so `entry_trouble` "
        "rises at once and the move to Meet is offered. "
        f"{problems_named(set(CallProblem) - COUNTED_CALL_PROBLEMS)} are recorded "
        "only: they follow you into Meet, or the window has closed. `joined` "
        "answers your Join presses so far and clears an earlier report, a "
        "blocked camera excepted (the next `call-token` clears that), as Daily "
        "seeing you in the room would; a later failure raises trouble again. "
        "`left` changes nothing. "
        "Kept only while arrivals are open on a confirmed Daily session; "
        f"outside that it is logged and nothing is stored. At most {_LIMIT}."
    ),
    status_code=status.HTTP_204_NO_CONTENT,
    responses=CALL_REPORT_RESPONSES,
)
async def report_call(_: CallReportedDep) -> None:
    return None
