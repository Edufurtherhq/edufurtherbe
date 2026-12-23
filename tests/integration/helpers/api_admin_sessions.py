"""What `test_api_admin_sessions.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
import itertools
from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import (
    add_session,
    add_session_type,
    make_public_mentor,
)

from conftest import bearer

ADMIN = "/api/v1/admin"


NOW = dt.datetime.now(dt.UTC)


#: A mentor cannot hold two live sessions at once, so each session the tests
#: book starts a minute after the last unless told when.
_SLOTS = itertools.count()


async def mentor(engine: AsyncEngine) -> tuple[UUID, str]:
    """A mentor with an offering, and the tag that finds only their sessions."""
    tag = uuid4().hex[:12]
    made = await make_public_mentor(engine, tag)
    await add_session_type(engine, made, name="CV review")
    return made, tag


async def booked(
    engine: AsyncEngine,
    mentor_id: UUID,
    status: str,
    *,
    starts_in: dt.timedelta | None = None,
    created_ago: dt.timedelta | None = None,
    respond_in: dt.timedelta | None = None,
    moved_from: UUID | None = None,
    mentee: UUID | None = None,
) -> UUID:
    session_id = await add_session(
        engine,
        mentor_id,
        status=status,
        starts_at=NOW
        + (starts_in if starts_in is not None else dt.timedelta(days=30, hours=next(_SLOTS))),
        attendance="pending",
        mentee=mentee,
    )
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE sessions SET created_at = COALESCE(CAST(:c AS timestamptz), created_at), "
                "respond_by = CAST(:r AS timestamptz), rescheduled_from_session_id = :m "
                "WHERE id = :s"
            ),
            {
                "s": session_id,
                "c": NOW - created_ago if created_ago is not None else None,
                "r": NOW + respond_in if respond_in is not None else None,
                "m": moved_from,
            },
        )
    return session_id


async def page(client: httpx.AsyncClient, token: str, **params: str) -> Any:
    response = await client.get(f"{ADMIN}/sessions", params=params, headers=bearer(token))
    assert response.status_code == 200, response.text
    return response.json()
