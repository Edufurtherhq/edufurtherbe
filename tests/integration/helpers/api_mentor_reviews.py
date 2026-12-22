"""What `test_api_mentor_reviews.py` shares with other test modules."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import add_availability, add_session_type, make_public_mentor

from conftest import add_user


@dataclass
class Profile:
    engine: AsyncEngine
    client: httpx.AsyncClient
    mentor: UUID
    offering: UUID

    async def reviewed(
        self,
        *,
        communication: int = 3,
        knowledge: int = 3,
        practicality: int = 3,
        support: int = 3,
        valuable: int = 5,
        #: Step 1's stars; `None` is a review written before they existed.
        overall: int | None = None,
        nps: int = 9,
        text_body: str = "Clear, and the advice was usable.",
        withdrawn: bool = False,
        author_name: tuple[str, str] = ("Fauziyah", "Fashola"),
        institution: str | None = None,
        days_ago: int = 1,
        #: Which offering the reviewed session was for; the fixture's own by default.
        session_type: UUID | None = None,
        #: A migrated review: the legacy type has no link to a session at all.
        legacy: bool = False,
    ) -> str:
        """One published review by a fresh mentee, written straight to the table.

        Direct rather than through `POST /reviews`: the write surface is proven
        by its own suite, and driving it here would make every aggregate test
        depend on the interval rule as well as the one it is about.
        """
        tag = uuid4().hex[:10]
        async with self.engine.begin() as conn:
            author = await add_user(
                conn,
                f"r-{tag}@example.test",
                first_name=author_name[0],
                last_name=author_name[1],
                primary_role="mentee",
                timezone="Africa/Lagos",
            )
            if institution is not None:
                await conn.execute(
                    text(
                        "INSERT INTO education_entries (user_id, school_name_raw) VALUES (:u, :s)"
                    ),
                    {"u": author, "s": institution},
                )
            session_id = (
                None
                if legacy
                else (
                    await conn.execute(
                        text(
                            "INSERT INTO sessions (mentor_id, mentee_id, session_type_id, "
                            "starts_at, duration_minutes, status) "
                            "VALUES (:m, :a, :t, now() - make_interval(days => :d), 45, "
                            "'completed') RETURNING id"
                        ),
                        {
                            "m": self.mentor,
                            "a": author,
                            "t": session_type or self.offering,
                            "d": days_ago,
                        },
                    )
                ).scalar_one()
            )
            review = (
                await conn.execute(
                    text(
                        "INSERT INTO reviews (session_id, reviewed_by, reviewed_for, "
                        "communication_rating, knowledge_rating, practicality_rating, "
                        "support_rating, valuable_rating, overall_rating, nps_recommend_score, "
                        "public_review, deleted_at) "
                        "VALUES (:s, :a, :m, :c, :k, :p, :su, :v, :o, :n, :body, "
                        "        CASE WHEN :gone THEN now() ELSE NULL END) RETURNING id"
                    ),
                    {
                        "s": session_id,
                        "a": author,
                        "m": self.mentor,
                        "c": communication,
                        "k": knowledge,
                        "p": practicality,
                        "su": support,
                        "v": valuable,
                        "o": overall,
                        "n": nps,
                        "body": text_body,
                        "gone": withdrawn,
                    },
                )
            ).scalar_one()
        return str(review)

    async def block(self) -> dict[str, Any]:
        """The `reviews` block on the public profile."""
        response = await self.client.get(f"/api/v1/mentors/{self.mentor}")
        return dict(response.json()["reviews"])

    async def listed(self, query: str = "") -> dict[str, Any]:
        response = await self.client.get(f"/api/v1/mentors/{self.mentor}/reviews{query}")
        return dict(response.json())

    async def card(self) -> dict[str, Any]:
        rows = (await self.client.get("/api/v1/mentors")).json()["data"]
        return next(row for row in rows if row["id"] == str(self.mentor))


async def a_profile(db_engine: AsyncEngine, api_client: httpx.AsyncClient) -> Profile:
    """A public, bookable mentor with one unclassified session type. Shared with
    `test_api_review_offerings`, whose `profile` fixture is this too."""
    tag = uuid4().hex[:8]
    mentor = await make_public_mentor(db_engine, tag)
    offering = await add_session_type(db_engine, mentor, name=f"CV review {tag}")
    # Bookable, so the mentor appears on the discovery card as well as the profile.
    await add_availability(db_engine, mentor, day_of_week=1, start="09:00", end="17:00")
    return Profile(engine=db_engine, client=api_client, mentor=mentor, offering=offering)
