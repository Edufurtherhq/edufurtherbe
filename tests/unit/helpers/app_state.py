"""A request carrying only what a dependency reads off `app.state`."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast


def request_with(**state: object) -> Any:
    return cast(Any, SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(**state))))
