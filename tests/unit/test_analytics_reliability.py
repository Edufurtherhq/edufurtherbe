"""Mentor reliability (decision 385): the pure arithmetic."""

from __future__ import annotations

from uuid import uuid4

from app.domain.analytics_reliability import (
    LEAST_RELIABLE,
    MIN_COUNTED,
    ReliableMentor,
    least_reliable,
    reliability,
)


def test_reliability_is_kept_over_counted_from_five() -> None:
    assert MIN_COUNTED == 5
    four_of_seven = reliability(kept=4, mentor_absent=1, late_cancel=1, expired=1)
    assert (four_of_seven.kept, four_of_seven.missed, four_of_seven.score) == (4, 3, 57.1)
    assert reliability(kept=3, expired=1).score is None
    assert reliability(kept=5).score == 100.0
    # Halves round up, as `rate` does: 7 of 8 is 87.5, 1 of 8 kept is 12.5.
    assert reliability(kept=1, mentor_absent=7).score == 12.5


def test_missed_is_the_sum_of_its_kinds() -> None:
    split = reliability(kept=2, mentor_absent=3, late_cancel=5, expired=7)
    assert (split.mentor_absent, split.late_cancel, split.expired) == (3, 5, 7)
    assert split.missed == 15


def mentor(name: str, kept: int, missed: int) -> ReliableMentor:
    return ReliableMentor(
        mentor_id=uuid4(),
        first_name=name,
        last_name=None,
        reliability=reliability(kept, mentor_absent=missed),
    )


def test_least_reliable_is_lowest_first_then_most_missed_then_name_and_capped() -> None:
    few = mentor("Few", 1, 1)
    worst = mentor("Worst", 1, 9)
    tied_more = mentor("Tied", 5, 5)
    tied_less = mentor("Alpha", 3, 3)
    fine = [mentor(f"Fine{n}", 10, 0) for n in range(5)]
    ordered = least_reliable([*fine, tied_less, few, tied_more, worst])
    assert len(ordered) == LEAST_RELIABLE == 5
    assert ordered[0] is worst
    # Same score: more missed first.
    assert ordered[1:3] == [tied_more, tied_less]
    # Under the minimum, never listed.
    assert few not in ordered
    assert [m.first_name for m in ordered[3:]] == ["Fine0", "Fine1"]
