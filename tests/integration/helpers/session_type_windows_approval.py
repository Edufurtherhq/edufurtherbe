"""What `test_session_type_windows_approval.py` shares with other test modules."""

from __future__ import annotations

from uuid import UUID

import httpx
from tests.integration.helpers.api_me_session_type_writes import URL

from conftest import api_token, bearer

LAGOS = "Africa/Lagos"


def window(**overrides: object) -> dict[str, object]:
    return {"day_of_week": 3, "start_time": "18:00", "end_time": "19:00", "timezone": LAGOS} | (
        overrides
    )


async def own(client: httpx.AsyncClient, auth: UUID, session_type: str) -> dict[str, object]:
    rows = (await client.get(URL, headers=bearer(api_token(auth)))).json()["data"]
    return next(row for row in rows if row["id"] == session_type)
