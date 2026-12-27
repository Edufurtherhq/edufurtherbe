"""Public pages kept in memory: each built once, served until it is too old.

The answer is the same for every caller, so a cache on the way may keep it
too, but only for the time this copy has left: no copy anywhere is older than
the page's own limit.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from fastapi import Response

from app.api.deps.core import within_window
from app.domain.analytics import TabCache
from app.domain.rate_limits import SlidingWindow, retry_after_seconds

__all__ = ["KeptPage", "KeptPages", "now", "within_public_budget"]

logger = logging.getLogger(__name__)


def within_public_budget(budget: SlidingWindow, what: str) -> None:
    """Spend one of ``budget``, or refuse `429` with `Retry-After`; the first
    refusal of a spell is logged once, naming ``what`` ran out."""
    within_window(
        budget,
        "too many requests; try again shortly",
        on_first_refusal=lambda: logger.warning(
            "%s over their budget; refusing until it frees", what
        ),
    )


@dataclass(frozen=True, slots=True)
class KeptPage[T]:
    """The page, and how many more seconds a cache may keep it."""

    page: T
    max_age: int

    def sent(self, response: Response) -> T:
        """The page, with the `Cache-Control` that says so."""
        response.headers["Cache-Control"] = f"public, max-age={self.max_age}"
        return self.page


def now() -> dt.datetime:
    """This moment, UTC: the one clock a page's age and its figures share."""
    return dt.datetime.now(dt.UTC)


class KeptPages:
    """One app's kept pages. **One build at a time**: whoever arrives while a
    page is being built waits for that copy, so a burst at the moment one
    expires costs one build. A build that fails keeps nothing."""

    def __init__(self) -> None:
        self._cache = TabCache()
        self._building = asyncio.Lock()

    async def page[T](
        self,
        key: tuple[object, ...],
        build: Callable[[], Awaitable[T]],
        *,
        seconds: int,
    ) -> KeptPage[T]:
        """``key``'s page as kept, else from ``build`` and kept ``seconds``."""
        kept: KeptPage[T] | None = self._kept(key)
        if kept is not None:
            return kept
        async with self._building:
            kept = self._kept(key)
            if kept is not None:
                return kept
            page = await build()
            built_at, keep_for = now(), dt.timedelta(seconds=seconds)
            self._cache.put(key, (page, built_at + keep_for), built_at, keep_for=keep_for)
            return KeptPage(page, seconds)

    def _kept[T](self, key: tuple[object, ...]) -> KeptPage[T] | None:
        moment = now()
        kept = self._cache.get(key, moment)
        if not isinstance(kept, tuple):
            return None
        page, until = kept
        return KeptPage(page, retry_after_seconds((until - moment).total_seconds()))
