"""Mentor reliability, counted (decision 385).

The rules are `domain.analytics_reliability`; this module turns them into
predicates over `sessions` from decision 384's reasons
(`analytics_delivery.reasons`), so a reason means the same on the delivery
rate and here. The provider's word is the `evidence` the settlement records on
its `no_show` event (`AttendanceEvidence`).
"""

from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.analytics_reliability import (
    Reliability,
    ReliableMentor,
    least_reliable,
    reliability,
)
from app.domain.attendance import AttendanceEvidence
from app.domain.enums import SessionStatus
from app.domain.mentor_stats import Window
from app.infra.db.analytics_delivery import reasons
from app.infra.db.analytics_scope import counted_session
from app.infra.db.analytics_sessions import is_started_in
from app.infra.db.models.sessions import Session, SessionEvent
from app.infra.db.models.user import User
from app.infra.db.session_stats import completed


def _observed() -> Any:
    """The provider saw the room when the session settled as a no-show."""
    return (
        select(SessionEvent.id)
        .where(
            SessionEvent.session_id == Session.id,
            SessionEvent.to_status == SessionStatus.NO_SHOW,
            SessionEvent.metadata_["evidence"].astext == AttendanceEvidence.OBSERVED.value,
        )
        .exists()
    )


def _kept_and_missed(notice: dt.timedelta) -> tuple[Any, Any]:
    """The two predicates, over new-app sessions only."""
    reason = reasons(notice)
    new_app = Session.legacy_bubble_id.is_(None)
    kept = and_(new_app, or_(completed(), reason["mentee_absent"]))
    missed = and_(
        new_app,
        or_(
            and_(or_(reason["mentor_absent"], reason["both_absent"]), _observed()),
            reason["late_cancel_mentor"],
            reason["expired"],
        ),
    )
    return kept, missed


def _counts(notice: dt.timedelta) -> tuple[Any, Any]:
    kept, missed = _kept_and_missed(notice)
    return func.count().filter(kept).label("kept"), func.count().filter(missed).label("missed")


async def mentor_reliability(
    session: AsyncSession, mentor: UUID, notice: dt.timedelta
) -> Reliability:
    """One mentor's, over every counted new-app session (the drawer's)."""
    kept, missed = (
        await session.execute(
            select(*_counts(notice)).where(Session.mentor_id == mentor, counted_session())
        )
    ).one()
    return reliability(int(kept), int(missed))


async def least_reliable_in(
    session: AsyncSession, window: Window, notice: dt.timedelta
) -> list[ReliableMentor]:
    """The Sessions tab's list: sessions starting in ``window``, scoped like
    every figure there (`is_started_in`)."""
    kept, missed = _kept_and_missed(notice)
    rows = await session.execute(
        select(User.id, User.first_name, User.last_name, *_counts(notice))
        .select_from(Session)
        .join(User, User.id == Session.mentor_id)
        .where(is_started_in(window, or_(kept, missed)))
        .group_by(User.id, User.first_name, User.last_name)
    )
    return least_reliable(
        [
            ReliableMentor(
                mentor_id=mentor,
                first_name=first,
                last_name=last,
                reliability=reliability(int(k), int(m)),
            )
            for mentor, first, last, k, m in rows.all()
        ]
    )
