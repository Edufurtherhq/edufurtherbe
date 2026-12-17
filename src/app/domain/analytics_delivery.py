"""Delivery rate and who missed, the reliability bet (decision 384).

**A session is due** when it was for a time inside the window (`starts_at`) and
should have happened: completed, a no-show, a late cancel, or a request that
expired unanswered. **Delivered** is completed, the sessions
`north_star.completed` counts. Everything else due is **missed**, each session
under one reason: the no-show's absent party (`session_stats.missed_by` on each
participant row, or `unrecorded` when neither row says), a late cancel by the
mentor or the mentee, or an expired request. A cancel is *late* inside the
mentee refund window (`RefundPolicy.mentee_cancel_notice`), one rule for both
parties; a cancel by an admin or the system is nobody's miss and is not due.

**The missed target is the strategy's no-show rate for the quarter** holding
the window's last day (2027 direction, "Quarterly targets"); a year with none
has no target. Missed share above it is off target.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, get_args

from app.domain.analytics import PLATFORM_TZ, Alert, AlertLink, Metric, Period
from app.domain.analytics_minutes import quarter_of
from app.domain.availability import local_day_start

#: The highest missed share each quarter may run at, in percent, Q1 first.
MISSED_TARGETS: Mapping[int, tuple[float, float, float, float]] = MappingProxyType(
    {2027: (35.0, 30.0, 27.0, 25.0)}
)

MissedKey = Literal[
    "mentor_absent",
    "mentee_absent",
    "both_absent",
    "unrecorded",
    "late_cancel_mentor",
    "late_cancel_mentee",
    "expired",
]
MISSED_KEYS: tuple[MissedKey, ...] = get_args(MissedKey)

#: The alert reads this many whole `PLATFORM_TZ` days, ending yesterday.
ALERT_DAYS = 7
#: Fewer sessions due than this in those days is too few to judge.
ALERT_MIN_DUE = 10


def missed_target(day: dt.date) -> float | None:
    targets = MISSED_TARGETS.get(day.year)
    return None if targets is None else targets[quarter_of(day).number - 1]


def missed_share(delivered: int, due: int) -> float | None:
    return None if due == 0 else 100 * (due - delivered) / due


def off_target(*, delivered: int, due: int, target: float | None) -> bool | None:
    share = missed_share(delivered, due)
    return None if target is None or share is None else share > target


def alert_week(today: dt.date) -> Period:
    """The `ALERT_DAYS` whole `PLATFORM_TZ` days before ``today``."""
    last = today - dt.timedelta(days=1)
    return Period(first=last - dt.timedelta(days=ALERT_DAYS - 1), last=last, tz=PLATFORM_TZ)


def delivery_rate_alert(*, delivered: int, due: int, today: dt.date) -> Alert | None:
    """An alert when `alert_week` had at least `ALERT_MIN_DUE` sessions due and
    missed more of them than its quarter's target, raised at the start of today."""
    target = missed_target(alert_week(today).last)
    if due < ALERT_MIN_DUE or not off_target(delivered=delivered, due=due, target=target):
        return None
    return Alert(
        key="delivery_off_target",
        title="Sessions going missed",
        body=(
            f"Only {delivered} of {due} sessions due in the last {ALERT_DAYS} days happened. "
            f"The target is to miss no more than {target:g}%."
        ),
        link=AlertLink(tab="sessions"),
        raised_at=local_day_start(today, PLATFORM_TZ),
    )


@dataclass(frozen=True, slots=True)
class Delivery:
    due: Metric
    delivered: Metric
    #: Delivered over due, a percentage.
    rate: Metric
    missed_target: float | None
    off_target: bool | None
    missed: dict[MissedKey, Metric]
