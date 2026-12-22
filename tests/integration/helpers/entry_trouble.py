"""What `test_entry_trouble.py` shares with other test modules."""

from __future__ import annotations

from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine


def join_url(session: dict[str, Any]) -> str:
    return f"/api/v1/sessions/{session['id']}/join"


def door_url(session: dict[str, Any]) -> str:
    return f"/api/v1/sessions/{session['id']}/door"


async def trouble(
    client: httpx.AsyncClient, setup: dict[str, Any], session_id: str
) -> tuple[bool | None, bool | None]:
    """`(mentor, mentee)` entry trouble as the mentor reads the session."""
    shown = await client.get(f"/api/v1/sessions/{session_id}", headers=setup["mentor_headers"])
    assert shown.status_code == 200, shown.text
    body = shown.json()
    return body["mentor"]["entry_trouble"], body["mentee"]["entry_trouble"]


async def by_role(engine: AsyncEngine, session_id: str, columns: str) -> dict[str, Any]:
    """Each party's `columns` of their participant row, by role."""
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(f"SELECT role, {columns} FROM session_participants WHERE session_id = :i"),  # noqa: S608
            {"i": session_id},
        )
        return {row.role: row for row in rows}


async def presses(engine: AsyncEngine, session_id: str) -> dict[str, tuple[int, bool]]:
    """Each role's unanswered presses, and whether a first one is recorded."""
    rows = await by_role(
        engine, session_id, "entry_attempts, entry_pending_since IS NOT NULL AS pending"
    )
    return {role: (row.entry_attempts, row.pending) for role, row in rows.items()}
