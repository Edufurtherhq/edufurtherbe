"""What `test_api_admin_analytics_behaviour.py` shares with other test modules."""

from __future__ import annotations

from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.posthog_fakes import (
    CARD_COLUMNS,
    Handler,
    body_of,
    funnel_answer,
    posthog_reader,
    rows,
    time_answer,
)

from app.core.config import Settings
from app.infra.storage.supabase import SupabaseStorage
from conftest import build_api_app

BASE = "/api/v1/admin/analytics"


class PostHog:
    """A fake PostHog: answers each query by its kind and name, and counts."""

    def __init__(
        self, *, login: tuple[int, int, int] = (100, 5, 0), down: bool = False, shared: int = 0
    ) -> None:
        self.login = login
        self.down = down
        self.shared = shared
        self.seen: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        query = body_of(request)["query"]
        self.seen.append(query)
        if self.down:
            return httpx.Response(502, text="bad gateway")
        if kind_of(query) == TIME_TO_CONVERT:
            return time_answer(5400.4)
        if query["kind"] == "FunnelsQuery":
            steps = range(len(query["series"]))
            # PostHog's step medians: none on the first, then 60.4 s per step.
            times = [None, *(60.4 * i for i in steps[1:])]
            return funnel_answer(*(50 - 10 * i for i in steps), medians=times)
        name = query["name"]
        if name == "admin_analytics_login_codes":
            return rows(["attempts", "failed", "failed_migrated"], list(self.login))
        if name == "admin_analytics_cards":
            return rows(CARD_COLUMNS, [10, 2, 1, 8, 2, 3, 8, 5, 1, 3.0, 6, 3, 2, 1, 2, 20])
        if name in ("admin_analytics_profile_sources", "admin_analytics_failed_routes"):
            return rows(["key", "count"], ["explore", 3], ["home", 1])
        if name == "admin_analytics_explore":
            return rows(["g", "searched", "led"], [1, 10, 4], [2, 8, 2])
        if name == "admin_analytics_explore_booked":
            return rows(["booked"], [2])
        if name == "admin_analytics_profile_links":
            return rows(["shared"], [self.shared])
        raise AssertionError(name)

    def asked(self, name: str) -> int:
        """Queries by name, else by kind: `FunnelsQuery` for a funnel's counts,
        `TIME_TO_CONVERT` for its time to complete."""
        return sum(1 for q in self.seen if q.get("name", kind_of(q)) == name)


TIME_TO_CONVERT = "time_to_convert"


def kind_of(query: dict[str, Any]) -> str:
    view = query.get("funnelsFilter", {}).get("funnelVizType")
    return TIME_TO_CONVERT if view == TIME_TO_CONVERT else str(query["kind"])


def app_for(
    engine: AsyncEngine,
    storage: SupabaseStorage | None,
    posthog: Handler | None,
    *,
    on: bool = True,
    **settings: Any,
) -> Any:
    app = build_api_app(
        engine, storage, Settings(_env_file=None, admin_analytics_enabled=on, **settings)
    )
    if posthog is not None:
        app.state.analytics_reader = posthog_reader(posthog, project="7")[0]
    return app


async def get(client: httpx.AsyncClient, token: str, path: str, **query: str) -> httpx.Response:
    return await client.get(BASE + path, params=query, headers={"Authorization": f"Bearer {token}"})
