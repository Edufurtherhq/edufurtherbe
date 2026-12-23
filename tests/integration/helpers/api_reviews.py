"""What `test_api_reviews.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import (
    add_session_type,
    make_public_mentor,
)

from conftest import add_user, api_token, bearer

#: A well-formed body, as words rather than numbers. Every test that is not
#: about validation starts from this and changes one thing.
BODY: dict[str, Any] = {
    "overall_rating": 4,
    "communication_rating": "great",
    "knowledge_rating": "okay",
    "practicality_rating": "great",
    "support_rating": "okay",
    "valuable_rating": 5,
    "nps_recommend_score": 9,
    "public_review": "He showed me what a strong portfolio actually looks like.",
}


@dataclass
class World:
    """One mentor with two offerings, and one mentee holding a token."""

    engine: AsyncEngine
    client: httpx.AsyncClient
    mentor: UUID
    mentee: UUID
    headers: dict[str, str]
    offering_a: UUID
    offering_b: UUID

    async def completed(
        self,
        offering: UUID | None,
        *,
        days_ago: int = 1,
        mentor: UUID | None = None,
        mentee: UUID | None = None,
    ) -> str:
        """A completed session on this offering — the world's mentor and mentee
        unless another party is named. The one session insert in this module."""
        async with self.engine.begin() as conn:
            row = await conn.execute(
                text(
                    "INSERT INTO sessions (mentor_id, mentee_id, session_type_id, "
                    "starts_at, duration_minutes, status) "
                    "VALUES (:m, :e, :t, :starts, 45, 'completed') RETURNING id"
                ),
                {
                    "m": mentor or self.mentor,
                    "e": mentee or self.mentee,
                    "t": offering,
                    "starts": dt.datetime.now(dt.UTC) - dt.timedelta(days=days_ago, hours=days_ago),
                },
            )
        return str(row.scalar_one())

    async def review(self, session_id: str, **changes: Any) -> httpx.Response:
        return await self.client.post(
            "/api/v1/reviews",
            json=BODY | {"session_id": session_id} | changes,
            headers=self.headers,
        )

    async def offered(self, mentor: UUID | None = None) -> list[dict[str, Any]]:
        """The `data` of the reviewable-sessions page.

        Behind a helper so the envelope itself is asserted in exactly one place —
        `test_the_list_comes_back_in_the_envelope` — rather than incidentally by
        every test that reads the list.
        """
        query = f"?mentor_id={mentor}" if mentor is not None else ""
        response = await self.client.get(
            f"/api/v1/me/reviewable-sessions{query}", headers=self.headers
        )
        return list(response.json()["data"])

    async def age(self, review_id: str, by: dt.timedelta) -> None:
        """Move a review's `created_at` back, which is how a window is crossed.

        The trigger overwrites `updated_at` on every write and cannot be told
        not to, so `created_at` is moved on its own — which is also the sharper
        test: the two windows must read `created_at`, and a fixture that moved
        both would pass even if they read `updated_at`.
        """
        async with self.engine.begin() as conn:
            await conn.execute(
                # Cast explicitly: an untyped parameter lets PostgreSQL resolve
                # `created_at - $1` through `timestamptz - timestamptz -> interval`,
                # and the UPDATE then fails on the column type rather than doing
                # arithmetic.
                text(
                    "UPDATE reviews SET created_at = created_at - CAST(:d AS interval) "
                    "WHERE id = :i"
                ),
                {"d": by, "i": review_id},
            )


@pytest_asyncio.fixture
async def world(db_engine: AsyncEngine, api_client: httpx.AsyncClient) -> World:
    tag = uuid4().hex[:8]
    mentor = await make_public_mentor(db_engine, tag)
    offering_a = await add_session_type(db_engine, mentor, name=f"CV review {tag}")
    offering_b = await add_session_type(db_engine, mentor, name=f"Interview prep {tag}")

    auth_id = uuid4()
    async with db_engine.begin() as conn:
        mentee = await add_user(
            conn,
            f"mentee-{tag}@example.test",
            auth_id=auth_id,
            first_name="Mo",
            primary_role="mentee",
            timezone="Africa/Lagos",
        )

    return World(
        engine=db_engine,
        client=api_client,
        mentor=mentor,
        mentee=mentee,
        headers=bearer(api_token(auth_id)),
        offering_a=offering_a,
        offering_b=offering_b,
    )
