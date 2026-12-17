"""The facts behind the admin Analytics alert banner (PRD 31, decision 324).

Three of PRD 30's four alerts, and decision 384's delivery alert, read the
database and are worked out here on every section request; `login_code_failed`
reads PostHog and joins with PR 5. The wording and thresholds are
`domain.analytics` and `domain.analytics_delivery`; this module only counts.

Booking requests and sign-ups leave out who the analytics leave out
(`analytics_scope`). A move is not a new request, and a migrated account is not
a sign-up. Delivery failures count every outbox row (`outbox.undelivered`): it
is the pipe's health, whoever the message was for.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.analytics import (
    PLATFORM_TZ,
    Alert,
    delivery_alert,
    newest_first,
    quiet_alert,
    yesterday,
)
from app.domain.analytics_delivery import alert_week, delivery_rate_alert
from app.domain.availability import local_date
from app.infra.db.analytics_delivery import delivery_counts
from app.infra.db.analytics_features import is_sign_up
from app.infra.db.analytics_sessions import is_request
from app.infra.db.models.platform import OutboxEvent
from app.infra.db.models.sessions import Session
from app.infra.db.models.user import User
from app.infra.db.outbox import undelivered
from app.infra.db.predicates import during


async def active_alerts(
    session: AsyncSession, now: dt.datetime, notice: dt.timedelta
) -> list[Alert]:
    """Every alert firing at ``now``, newest first; ``notice`` is the mentee
    refund window, which decides a late cancel (decision 384)."""
    last_request = await session.scalar(select(func.max(Session.created_at)).where(is_request()))
    last_signup = await session.scalar(select(func.max(User.created_at)).where(is_sign_up()))
    today = local_date(PLATFORM_TZ, now)
    failed = await session.scalar(
        select(func.count())
        .select_from(OutboxEvent)
        .where(
            undelivered(),
            during(OutboxEvent.updated_at, yesterday(today).window),
        )
    )
    delivered, missed = await delivery_counts(session, [alert_week(today).window], notice)
    due = delivered[0] + sum(counts[0] for counts in missed.values())
    return newest_first(
        [
            delivery_rate_alert(delivered=delivered[0], due=due, today=today),
            quiet_alert("no_booking_requests", last_request, now),
            quiet_alert("no_signups", last_signup, now),
            delivery_alert(int(failed or 0), today),
        ]
    )
