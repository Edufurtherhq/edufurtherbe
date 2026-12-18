"""The admin Sessions page: the status tiles and the list (decision 388), and
one session's drawer (decision 389).

Read-only. Every live admin grant may look, `limited_access` included.
`summary` is declared first, so a session drawer at `/sessions/{session_id}`
can never read it as an id.
"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.deps import AdminSessionDep, AdminSessionRowsDep, AdminSessionsSummaryDep
from app.api.routes.admin import ADMIN_RESPONSES
from app.api.schemas.admin_sessions import (
    AdminSessionRead,
    AdminSessionRowRead,
    AdminSessionsSummaryRead,
)
from app.api.schemas.common import Page

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])

_CHAINS = (
    "**Each move chain is one session**, its latest: a move ends the old "
    "session (`cancelled`, or `withdrawn` while still a request, with reason "
    "`rescheduled`) and books a new one, and the old one is left out."
)
_SEARCH = (
    "`q` is a whole session id (that session's chain, as its latest session; "
    "an id that matches nothing finds nothing) or part of the mentor's or "
    "mentee's name or email, ignoring case. `date_from` and `date_to` bound "
    "`starts_at`, both inclusive, as instants with an offset: send the start "
    "and end of the day in the admin's own zone."
)


@router.get(
    "/sessions/summary",
    response_model=AdminSessionsSummaryRead,
    summary="The Sessions page's status tiles",
    description=(
        f"How many sessions each of the eight statuses holds, the total, and the "
        f"tiles' two notes (`respond_soon`, `starting_soon`). {_CHAINS}\n\n"
        f"{_SEARCH} The counts never follow a status, so every tile stays "
        "while one is picked.\n\nEvery live admin grant may look."
    ),
    responses=ADMIN_RESPONSES,
)
async def admin_sessions_summary(summary: AdminSessionsSummaryDep) -> AdminSessionsSummaryRead:
    return summary


@router.get(
    "/sessions",
    response_model=Page[AdminSessionRowRead],
    summary="Every session, searched and paged",
    description=(
        f"Sessions across the platform, one page at a time. {_CHAINS}\n\n"
        f"{_SEARCH} `status` narrows to one status.\n\n"
        "`sort`: `newest_booking` (when booked, newest first; the default), "
        "`oldest_booking`, `waiting_longest` (the mentor's `respond_by` "
        "deadline, earliest first, and the start where there is none) or "
        "`starts_soonest` (the start, earliest first). Pass `next_cursor` back "
        "as `cursor` with the same filters and sort; a cursor from another sort "
        "is a `422`. The total is the summary's.\n\nEvery live admin grant may look."
    ),
    responses=ADMIN_RESPONSES,
)
async def admin_session_rows(rows: AdminSessionRowsDep) -> Page[AdminSessionRowRead]:
    return rows


@router.get(
    "/sessions/{session_id}",
    response_model=AdminSessionRead,
    summary="One session in full, for the drawer",
    description=(
        "The list's row for any session id: an id of a session that was moved "
        "reads the chain's latest session, as `q` does on the list. Plus the "
        "topic, the booking message, the intake answers, the measured minutes, "
        "each party's leaving, time in the room and missed reason, and "
        "`events`: the timeline, oldest first, across the session's whole move "
        "chain. A move is one `moved` card, never also a `cancelled` or "
        "`withdrawn` one.\n\nEvery live admin grant may look; an unknown id is a `404`."
    ),
    responses=ADMIN_RESPONSES,
)
async def admin_session(detail: AdminSessionDep) -> AdminSessionRead:
    return detail
