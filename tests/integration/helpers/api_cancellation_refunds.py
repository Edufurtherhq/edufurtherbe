"""What `test_api_cancellation_refunds.py` shares with other test modules."""

from __future__ import annotations

from typing import Any

import httpx

from conftest import A_REASON


async def cancel(
    client: httpx.AsyncClient, booking: dict[str, Any], by: str, **body: Any
) -> httpx.Response:
    return await client.post(
        f"/api/v1/sessions/{booking['id']}/cancel", json={**A_REASON, **body}, headers=booking[by]
    )
