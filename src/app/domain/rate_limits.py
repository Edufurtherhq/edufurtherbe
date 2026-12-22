"""At most so many events in any window: a sliding log (decision 242).

Pure: the caller passes the time, so the rule is tested without a clock. A
sliding log rather than a fixed window, so a burst cannot spend two windows'
worth across a boundary; it holds at most `limit` timestamps.

A window held in memory is a `SlidingWindow`, refused through
`api.deps.core.within_window`; one counted from rows on the database clock is
`infra.db.per_user_cap.refuse_over_window`. Both say when to retry with
`retry_after_seconds`.
"""

from __future__ import annotations

import datetime as dt
import math
from collections import OrderedDict, deque
from collections.abc import Hashable
from dataclasses import dataclass, field


def retry_after_seconds(remaining: float) -> int:
    """``remaining`` seconds as a `Retry-After` value: whole seconds, rounded
    up, never below one, since "retry in 0 seconds" invites a loop. The one
    rounding every rate limit's refusal uses."""
    return max(1, math.ceil(remaining))


def window_retry_after(freeing_at: dt.datetime, now: dt.datetime, window: dt.timedelta) -> int:
    """`Retry-After` until the row made at `freeing_at` leaves a `window`
    ending `now`. The caller passes the row whose ageing out brings the count
    back under the limit, so this is when the next event is allowed."""
    return retry_after_seconds((freeing_at + window - now).total_seconds())


@dataclass
class SlidingWindow:
    """At most `limit` events in any `window_seconds`."""

    limit: int
    window_seconds: float
    _events: deque[float] = field(default_factory=deque)
    #: Refusals since the last event was allowed; 1 marks the start of a spell.
    refusals: int = 0

    def allow(self, now: float) -> bool:
        """Record an event at `now` if one is allowed, and say whether it was.
        A refusal is not recorded, so it costs nothing against the window."""
        self._prune(now)
        if len(self._events) >= self.limit:
            self.refusals += 1
            return False
        self._events.append(now)
        self.refusals = 0
        return True

    def take(self, now: float) -> tuple[bool, bool]:
        """`allow`, and whether a refusal is the first of its spell: the one
        a caller logs, so a flood never becomes a log flood."""
        allowed = self.allow(now)
        return allowed, not allowed and self.refusals == 1

    def _prune(self, now: float) -> None:
        while self._events and self._events[0] <= now - self.window_seconds:
            self._events.popleft()

    def retry_after(self, now: float) -> int:
        """`wait` as a `Retry-After` value: whole seconds, rounded up, at least 1."""
        return retry_after_seconds(self.wait(now))

    def wait(self, now: float) -> float:
        """Seconds until one more event would be allowed: 0 while one is."""
        self._prune(now)
        if len(self._events) < self.limit:
            return 0.0
        # It holds at most `limit` events, so the oldest is the one to wait for.
        return self._events[0] + self.window_seconds - now


@dataclass
class KeyedSlidingWindows:
    """A `SlidingWindow` per key, such as one per invite, holding at most
    `max_keys` of them so a stream of new keys cannot grow it without bound.

    Past `max_keys` the least recently used key is forgotten, which can only
    ever allow an event, never refuse one wrongly.
    """

    limit: int
    window_seconds: float
    max_keys: int
    _windows: OrderedDict[Hashable, SlidingWindow] = field(default_factory=OrderedDict)

    def window(self, key: Hashable) -> SlidingWindow:
        """The key's window, made on first use and marked recently used."""
        found = self._windows.get(key)
        if found is not None:
            self._windows.move_to_end(key)
            return found
        made = SlidingWindow(self.limit, self.window_seconds)
        self._windows[key] = made
        while len(self._windows) > self.max_keys:
            self._windows.popitem(last=False)
        return made
