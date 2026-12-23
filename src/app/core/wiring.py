"""The one way code reads an adapter the composition root may have wired."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

__all__ = ["wired"]


def wired[T](state: Any, name: str, otherwise: Callable[[], T]) -> T:
    """What `app.state` carries as ``name``, else what ``otherwise`` builds.

    **By presence, never by truth**: a wired adapter that happens to be falsy is
    still the one to use, and building the real one in its place would call the
    vendor it stands in for.
    """
    found: T | None = getattr(state, name, None)
    return otherwise() if found is None else found
