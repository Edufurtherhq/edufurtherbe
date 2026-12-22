"""What `test_api_mentor_profile_sections.py` shares with other test modules."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine


async def add_award(
    engine: AsyncEngine,
    user: object,
    *,
    title: str = "Chevening",
    institution: str = "Oxford",
    year: int | None = 2024,
    evidence_url: str | None = "https://private.example/proof.pdf",
    deleted: bool = False,
) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO user_awards "
                "(user_id, title, institution, year, evidence_url, deleted_at) "
                "VALUES (:u, :t, :i, :y, :e, CASE WHEN :d THEN now() END)"
            ),
            {"u": user, "t": title, "i": institution, "y": year, "e": evidence_url, "d": deleted},
        )


async def add_language(engine: AsyncEngine, user: object, display_name: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO user_languages (user_id, language_id) "
                "SELECT :u, id FROM languages WHERE display_name = :n"
            ),
            {"u": user, "n": display_name},
        )
