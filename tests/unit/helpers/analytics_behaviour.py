"""What `test_analytics_behaviour.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import UUID

from app.domain.mentor_stats import Window

WINDOW = Window(
    since=dt.datetime(2026, 11, 1, tzinfo=dt.UTC), until=dt.datetime(2026, 11, 8, tzinfo=dt.UTC)
)


#: An internal account (an admin or a demo address), as the database lists it.
ADMIN = UUID("0190aaaa-0000-7000-8000-00000000000a")


INTERNAL = (ADMIN,)


LEFT_OUT = f"NOT has(['{ADMIN}'], distinct_id)"


def person(key: str, value: str, operator: str = "exact") -> dict[str, Any]:
    return {"type": "person", "key": key, "operator": operator, "value": [value]}
