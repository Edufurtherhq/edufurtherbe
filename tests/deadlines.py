"""Deadlines on clocks a test controls."""

from __future__ import annotations

from app.infra.pacing import ROW_ALLOWANCE_SECONDS, Deadline


def with_left(seconds: float) -> Deadline:
    """A deadline ``seconds`` away on a clock that does not move."""
    return Deadline(seconds, clock=lambda: 0.0)


def with_one_row_left() -> Deadline:
    """Time for exactly one row: every reading after the first is a second on."""
    readings = iter([0.0])
    return Deadline(ROW_ALLOWANCE_SECONDS, clock=lambda: next(readings, 1.0))
