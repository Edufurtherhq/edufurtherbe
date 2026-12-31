"""Whether a job has time to start another row: one rule for every paced step.

A scheduled job has one time limit, set by QStash, and most of its steps are
serial calls to outside services. A step that starts a row it cannot finish
runs the whole job out, so each asks here before every row. What is left waits,
untouched, for the next run.
"""

from __future__ import annotations

import datetime as dt
import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass

logger = logging.getLogger(__name__)

#: Seconds a row needs left before it is started: two full reads of the slowest
#: vendor (15 seconds each), for a slow call and one retry. `test_pacing` holds
#: every paced client's timeout to it. **Not a guarantee**: a vendor that keeps
#: answering `429` and asks for long waits can still hold one row past it.
ROW_ALLOWANCE_SECONDS = 30.0


@dataclass(frozen=True, slots=True)
class Deadline:
    """An instant on ``clock`` after which no more work is started."""

    at: float
    clock: Callable[[], float] = time.monotonic

    @classmethod
    def after(
        cls, budget: dt.timedelta, *, clock: Callable[[], float] = time.monotonic
    ) -> Deadline:
        """The deadline ``budget`` from now."""
        return cls(clock() + budget.total_seconds(), clock)

    def allows(self, seconds: float = 0.0) -> bool:
        """Whether there is time left, and at least ``seconds`` of it."""
        left = self.at - self.clock()
        return left > 0 and left >= seconds

    def stops(self, step: str, seconds: float = ROW_ALLOWANCE_SECONDS) -> bool:
        """Whether ``step`` must stop before its next row, which may take
        ``seconds``; logged when so."""
        if self.allows(seconds):
            return False
        logger.info("%s stopped at the job's time budget", step)
        return True


#: For a request sending only its own rows: nothing to pace.
NO_DEADLINE = Deadline(math.inf)
