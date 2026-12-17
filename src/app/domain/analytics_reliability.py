"""Mentor reliability (decision 385, the reliability bet): of the sessions a
mentor could keep or miss, how many they kept.

**Counted only where the mentor's part is known**, so a mentor is never marked
down on a guess:

* **kept**: completed, or only the mentee was absent;
* **missed**: the mentor absent (alone or with the mentee) where the provider
  saw the room (`AttendanceEvidence.OBSERVED`), a late cancel by the mentor,
  or a request the mentor never answered (expired);
* **neither**: an absence settled on Join presses alone, since a mentor on
  their own link may never press Join (the legacy data showed this inflating
  mentor absence), a mentee's late cancel, an unrecorded no-show, and any
  session migrated from the legacy app.

The reasons themselves are decision 384's (`analytics_delivery`); this module
holds the minimum, the score and the order of the list.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from app.domain.analytics import rate

#: Counted sessions before a score is shown: fewer says too little.
MIN_COUNTED = 5
#: How many mentors the Sessions tab lists.
LEAST_RELIABLE = 5


@dataclass(frozen=True, slots=True)
class Reliability:
    kept: int
    #: What was missed, by kind: absent where the provider saw the room, a
    #: late cancel by the mentor, a request never answered.
    mentor_absent: int
    late_cancel: int
    expired: int
    score: float | None

    @property
    def missed(self) -> int:
        return self.mentor_absent + self.late_cancel + self.expired


def reliability(
    kept: int, *, mentor_absent: int = 0, late_cancel: int = 0, expired: int = 0
) -> Reliability:
    """Kept over kept and missed, as `rate` has it; null under `MIN_COUNTED`."""
    counted = kept + mentor_absent + late_cancel + expired
    score = rate(kept, counted) if counted >= MIN_COUNTED else None
    return Reliability(
        kept=kept,
        mentor_absent=mentor_absent,
        late_cancel=late_cancel,
        expired=expired,
        score=score,
    )


@dataclass(frozen=True, slots=True)
class ReliableMentor:
    mentor_id: UUID
    first_name: str | None
    last_name: str | None
    reliability: Reliability


def least_reliable(mentors: Sequence[ReliableMentor]) -> list[ReliableMentor]:
    """The `LEAST_RELIABLE` mentors with a score, lowest first, then most
    missed, then by name and id, so the order is total."""

    def order(mentor: ReliableMentor) -> tuple[float, int, str, str, str]:
        return (
            mentor.reliability.score or 0.0,
            -mentor.reliability.missed,
            mentor.last_name or "",
            mentor.first_name or "",
            str(mentor.mentor_id),
        )

    scored = [m for m in mentors if m.reliability.score is not None]
    return sorted(scored, key=order)[:LEAST_RELIABLE]
