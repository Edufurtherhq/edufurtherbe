"""Rules about instants that every layer shares.

**A naive datetime is refused, never assumed to be UTC.** asyncpg binds a
``timestamptz`` by calling ``astimezone``, which on a naive value resolves
against the host's zone, and a window compared against ``timestamptz`` columns
must name its own. Guessing is how a figure shifts by the server's offset.
"""

from __future__ import annotations

import datetime as dt

__all__ = ["require_aware"]


def require_aware(moment: dt.datetime, message: str) -> None:
    """Raise `ValueError(message)` when ``moment`` carries no zone. The caller
    names what it needed the instant for, so the refusal says where it came from."""
    if moment.tzinfo is None:
        raise ValueError(message)
