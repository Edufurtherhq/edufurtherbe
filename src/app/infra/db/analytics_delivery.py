"""Delivery rate and who missed, counted (decision 384).

The rules are `domain.analytics_delivery`; this module turns each reason into a
predicate over `sessions` from the rules that already exist: who missed is
`session_stats.missed_by` on each party's row, who cancelled is
`session_stats.canceller` on the newest `cancelled` event (as
`session_stats.cancellations` reads it), and a session is placed and scoped by
`analytics_sessions.started`. Every reason is a `Measure`, so one statement reads
any number of windows (`analytics_scope.per_window_each`).
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from typing import Any

from sqlalchemy import and_, exists, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.domain.analytics_delivery import MISSED_KEYS, MissedKey
from app.domain.enums import SessionStatus
from app.domain.mentor_stats import Window
from app.infra.db.analytics_scope import Measure, per_window_each
from app.infra.db.analytics_sessions import completed_in, started
from app.infra.db.models.sessions import Session, SessionEvent
from app.infra.db.session_stats import BY_MENTEE, BY_MENTOR, canceller, missed_by

_NEWER = aliased(SessionEvent, name="newer_cancellation")


def _cancelled_late(notice: dt.timedelta, by: str) -> Any:
    """Cancelled by ``by`` with less than ``notice`` to go, on the newest
    `cancelled` event: exactly ``notice`` is in time, as the refund rule has it."""
    event = SessionEvent
    newer = exists(
        select(_NEWER.id).where(
            # The event's own session: `Session` here would not correlate
            # through the explicit `correlate` below and cross-join instead.
            _NEWER.session_id == event.session_id,
            _NEWER.to_status == SessionStatus.CANCELLED,
            or_(
                _NEWER.created_at > event.created_at,
                and_(_NEWER.created_at == event.created_at, _NEWER.id > event.id),
            ),
        )
    )
    late = (
        select(event.id)
        .where(
            event.session_id == Session.id,
            event.to_status == SessionStatus.CANCELLED,
            # `+` binds ``notice`` as an interval; `starts_at - notice` binds it
            # as a timestamp and matches nothing.
            event.created_at + notice > Session.starts_at,
            canceller(event.actor_id, event.actor_type) == by,
            not_(newer),
        )
        .correlate(Session)
        .exists()
    )
    return and_(Session.status == SessionStatus.CANCELLED, late)


def _reasons(notice: dt.timedelta) -> dict[MissedKey, Any]:
    no_show = Session.status == SessionStatus.NO_SHOW
    mentor, mentee = missed_by(Session.mentor_id), missed_by(Session.mentee_id)
    return {
        "mentor_absent": and_(no_show, mentor, not_(mentee)),
        "mentee_absent": and_(no_show, mentee, not_(mentor)),
        "both_absent": and_(no_show, mentor, mentee),
        "unrecorded": and_(no_show, not_(mentor), not_(mentee)),
        "late_cancel_mentor": _cancelled_late(notice, BY_MENTOR),
        "late_cancel_mentee": _cancelled_late(notice, BY_MENTEE),
        "expired": Session.status == SessionStatus.EXPIRED,
    }


def measures(notice: dt.timedelta) -> list[Measure]:
    """Delivered, then each of `MISSED_KEYS`, as measures of a window."""
    reasons = _reasons(notice)

    def reason(key: MissedKey) -> Measure:
        return lambda window: started(window, reasons[key])

    return [completed_in, *(reason(key) for key in MISSED_KEYS)]


async def delivery_counts(
    session: AsyncSession, windows: Sequence[Window], notice: dt.timedelta
) -> tuple[list[int], dict[MissedKey, list[int]]]:
    """Delivered per window, and each missed reason per window."""
    delivered, *missed = await per_window_each(session, windows, *measures(notice))
    return (
        [int(x) for x in delivered],
        {key: [int(x) for x in counts] for key, counts in zip(MISSED_KEYS, missed, strict=True)},
    )
