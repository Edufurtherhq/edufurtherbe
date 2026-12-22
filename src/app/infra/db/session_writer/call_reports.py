"""What the embedded call page reports (decision 393).

The page sees Daily's own errors, which the press heuristic (decision 392)
can only guess at. A report is the caller's word about **their own** row, so
it is written to that row alone, scoped in the query, and never touches the
other party's.
"""

from __future__ import annotations

import datetime as dt
import logging
from uuid import UUID

from sqlalchemy import ColumnElement, and_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.attendance import IN_ROOM_CALL_PROBLEMS, counted_problem, entry_trouble_applies
from app.domain.enums import CallOutcome, CallProblem
from app.infra.db.models import SessionParticipant
from app.infra.db.room_stays import report_answered_by_a_join
from app.infra.db.session_writer.attendance import venue_row

__all__ = ["clear_camera_report", "report_call"]

logger = logging.getLogger(__name__)


def _own(session_id: UUID, actor_id: UUID) -> ColumnElement[bool]:
    """The caller's own participant row, and nobody else's."""
    return and_(SessionParticipant.session_id == session_id, SessionParticipant.user_id == actor_id)


async def report_call(
    session: AsyncSession,
    session_id: UUID,
    actor_id: UUID,
    *,
    outcome: CallOutcome,
    problem: CallProblem | None,
    now: dt.datetime,
    opens_before: dt.timedelta,
) -> None:
    """Record the caller's report on their own participant row. Does not commit.

    A stranger is `NotFoundError` (`venue_row` is scoped to a party). Every
    report is logged, for knowing why calls fail; one is **kept only where and
    while entry trouble is asked** (`entry_trouble_applies`: a confirmed Daily
    session, arrivals open), so a report from an early or stale page cannot
    raise trouble later:

    - a problem in `COUNTED_CALL_PROBLEMS` becomes ``call_trouble_type`` and
      ``call_trouble_at``, the latest replacing any before it;
    - ``joined`` clears an earlier one a join answers
      (`report_answered_by_a_join`);
    - anything else is recorded in the log only.
    """
    row = await venue_row(session, session_id, actor_id)
    counted = counted_problem(outcome, problem)
    logger.info(
        "call report for session %s: %s %s by the %s",
        session_id,
        outcome.value,
        problem.value if problem else "-",
        "mentor" if row["is_mentor"] else "mentee",
    )
    applies = entry_trouble_applies(
        status=row["status"],
        provider=row["meeting_provider"],
        has_room=bool(row["external_room_id"]),
        starts_at=row["starts_at"],
        duration_minutes=int(row["duration_minutes"]),
        now=now,
        opens_before=opens_before,
    )
    if not applies:
        return
    if counted is not None:
        await session.execute(
            update(SessionParticipant)
            .where(_own(session_id, actor_id))
            .values(call_trouble_type=counted.value, call_trouble_at=now)
        )
    elif outcome is CallOutcome.JOINED:
        await session.execute(
            update(SessionParticipant)
            .where(_own(session_id, actor_id), report_answered_by_a_join())
            .values(call_trouble_type=None, call_trouble_at=None)
        )


async def clear_camera_report(session: AsyncSession, session_id: UUID, actor_id: UUID) -> None:
    """A new attempt starts with the caller's camera report cleared (decision
    393): the page asks `call-token` on every attempt, and reports again if the
    camera is still blocked. Nothing else clears it, since it can be reported
    before the join it belongs to. The caller's own row only. Does not commit."""
    await session.execute(
        update(SessionParticipant)
        .where(
            _own(session_id, actor_id),
            SessionParticipant.call_trouble_type.in_([str(p) for p in IN_ROOM_CALL_PROBLEMS]),
        )
        .values(call_trouble_type=None, call_trouble_at=None)
    )
