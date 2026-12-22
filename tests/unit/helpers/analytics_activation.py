"""What `test_analytics_activation.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
from uuid import uuid4

from app.domain.analytics_activation import (
    ApprovedMentor,
    Stood,
)

APPROVED = dt.datetime(2026, 11, 1, 9, tzinfo=dt.UTC)


DAY = dt.timedelta(days=1)


def stood(since: dt.timedelta, until: dt.timedelta | None = None) -> Stood:
    """A row standing from ``since`` until ``until`` (``None``: still),
    relative to `APPROVED` (negative: before approval)."""
    return Stood(since=APPROVED + since, until=None if until is None else APPROVED + until)


def mentor(
    *,
    hours: dt.timedelta | None = None,
    own_type: dt.timedelta | None = None,
    booked: bool = False,
    delivered: bool = False,
    calendar: bool = False,
    consented: bool = True,
    spans: tuple[list[Stood], list[Stood]] | None = None,
) -> ApprovedMentor:
    """A mentor approved at `APPROVED`; ``hours`` and ``own_type`` are when
    each was set and still stands, or ``spans`` gives both lists."""
    if spans is None:
        spans = (
            [] if hours is None else [stood(hours)],
            [] if own_type is None else [stood(own_type)],
        )
    return ApprovedMentor(
        user_id=uuid4(),
        approved_at=APPROVED,
        hours=spans[0],
        own_types=spans[1],
        booked=booked,
        delivered=delivered,
        calendar=calendar,
        consented=consented,
    )
