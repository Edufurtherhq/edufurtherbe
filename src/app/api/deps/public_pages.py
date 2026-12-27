"""A public page kept in memory: built once, served until it is too old.

The answer is the same for every caller, so a cache on the way may keep it
too, but only for the time this copy has left: no copy anywhere is older than
the page's own limit.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from fastapi import Response

from app.domain.analytics import TabCache
from app.domain.rate_limits import retry_after_seconds

__all__ = ["KeptPage", "kept_page"]


@dataclass(frozen=True, slots=True)
class KeptPage[T]:
    """The page, and how many more seconds a cache may keep it."""

    page: T
    max_age: int

    def sent(self, response: Response) -> T:
        """The page, with the `Cache-Control` that says so."""
        response.headers["Cache-Control"] = f"public, max-age={self.max_age}"
        return self.page


async def kept_page[T](
    cache: TabCache,
    key: tuple[object, ...],
    build: Callable[[], Awaitable[T]],
    *,
    now: dt.datetime,
    seconds: int,
) -> KeptPage[T]:
    """``key``'s page from ``cache``, else ``build`` it and keep it ``seconds``."""
    kept = cache.get(key, now)
    if isinstance(kept, tuple):
        page, until = kept
        return KeptPage(page, retry_after_seconds((until - now).total_seconds()))
    page = await build()
    keep_for = dt.timedelta(seconds=seconds)
    cache.put(key, (page, now + keep_for), now, keep_for=keep_for)
    return KeptPage(page, seconds)
