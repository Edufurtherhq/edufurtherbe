"""Every `APIRoute` an application serves, through its included routers.

One walker for the tests that inspect routes (rule 8): FastAPI wraps an included
router, so `app.routes` alone lists the wrappers, not the operations.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from fastapi.routing import APIRoute


def api_routes(routes: list[Any]) -> Iterator[APIRoute]:
    """Each operation's route, included routers unwrapped."""
    for route in routes:
        if hasattr(route, "original_router"):
            yield from api_routes(route.original_router.routes)
        elif isinstance(route, APIRoute):
            yield route
