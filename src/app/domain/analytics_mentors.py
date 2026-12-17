"""Supply's delivering mentors (decision 386, the supply bet).

**An active mentor completed at least one session in the window** (the
strategy's definition, "Active mentors are those with at least one completed
session in the quarter"), counted once however many they held; a session is
completed and placed as `north_star.completed` counts it. The quarter's figure
is the same count from the quarter's first day through the window's last day,
against the strategy's target for that quarter. The top-ten share reads
decision 281's minutes rule. This module holds only the targets and the
arithmetic.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType

from app.domain.analytics import rate, ratio
from app.domain.analytics_minutes import Quarter, for_quarter

#: Active mentors to reach in each quarter, Q1 first (EduFurther strategy,
#: 2027 direction, "Quarterly targets"; owner, 2026-12-17).
ACTIVE_MENTOR_TARGETS: Mapping[int, tuple[int, int, int, int]] = MappingProxyType(
    {2027: (25, 40, 60, 80)}
)

#: How many of the busiest mentors the concentration figure covers.
TOP_MENTORS = 10


def top_share(minutes_by_mentor: Sequence[int]) -> float | None:
    """The busiest `TOP_MENTORS` mentors' minutes over everyone's, as `rate`
    has it; null with no minutes."""
    top = sum(sorted(minutes_by_mentor, reverse=True)[:TOP_MENTORS])
    return rate(top, sum(minutes_by_mentor))


def per_mentor(sessions: int, mentors: int) -> float | None:
    """Completed sessions per active mentor, one decimal; null with none."""
    return ratio(sessions, mentors, 1)


@dataclass(frozen=True, slots=True)
class ActiveQuarter:
    quarter: Quarter
    active: int
    target: int | None
    reached: bool | None


def active_quarter(quarter: Quarter, active: int) -> ActiveQuarter:
    """``active`` mentors so far in ``quarter``, against its target."""
    target = for_quarter(ACTIVE_MENTOR_TARGETS, quarter)
    reached = None if target is None else active >= target
    return ActiveQuarter(quarter=quarter, active=active, target=target, reached=reached)


@dataclass(frozen=True, slots=True)
class MentorSupply:
    """Who delivered in the window, and who could have."""

    active: int
    approved: int
    bookable: int
    sessions_per_mentor: float | None
    top_share: float | None
    quarter: ActiveQuarter
    #: The same over the previous period; ``None`` when nothing is compared.
    active_previous: int | None = None
    top_share_previous: float | None = None
