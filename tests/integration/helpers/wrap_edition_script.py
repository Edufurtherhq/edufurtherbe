"""What `test_wrap_edition_script.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
import random
import uuid
from collections.abc import AsyncIterator, Sequence
from typing import Any

import pytest_asyncio
import yaml
from scripts import wrap_edition as script
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import add_session

from app.infra.etl.cli import EXIT_OK
from conftest import add_user

NOW = dt.datetime(2026, 12, 18, 9, 0, tzinfo=dt.UTC)


APP = "https://app.example.test"


async def call(engine: AsyncEngine, *argv: str, now: dt.datetime = NOW) -> int:
    return await script.run(engine, script.parser().parse_args(argv), now=now, app_base_url=APP)


async def edition_row(engine: AsyncEngine, key: str) -> dict[str, Any] | None:
    async with engine.connect() as conn:
        row = (
            (await conn.execute(text("SELECT * FROM wrap_editions WHERE key = :k"), {"k": key}))
            .mappings()
            .first()
        )
    return dict(row) if row else None


class Fresh:
    """A key and a year no other edition uses; the edition is deleted after."""

    def __init__(self, key: str, year: int) -> None:
        self.key, self.year = key, year

    def create(self, *extra: str) -> Sequence[str]:
        return (
            "create", "--key", self.key, "--kind", "platform", "--year", str(self.year),
            "--audience", "approved_mentor", "--design", "v2", *extra,
        )  # fmt: skip


@pytest_asyncio.fixture
async def fresh(db_engine: AsyncEngine) -> AsyncIterator[Fresh]:
    async with db_engine.connect() as conn:
        used = set(
            (await conn.execute(text("SELECT year FROM wrap_editions WHERE kind = 'platform'")))
            .scalars()
            .all()
        )
    year = random.choice([y for y in range(2021, 2101) if y not in used])  # noqa: S311
    made = Fresh(f"t_{uuid.uuid4().hex[:12]}", year)
    yield made
    async with db_engine.begin() as conn:
        await conn.execute(text("DELETE FROM wrap_editions WHERE key = :k"), {"k": made.key})


async def created(engine: AsyncEngine, fresh: Fresh) -> dict[str, Any]:
    assert await call(engine, *fresh.create()) == EXIT_OK
    row = await edition_row(engine, fresh.key)
    assert row is not None
    return row


@pytest_asyncio.fixture(name="letter")
async def letter_fixture(db_engine: AsyncEngine) -> AsyncIterator[str]:
    """A mentor letter edition over March 2019, which no other fixture writes
    sessions into; deleted after."""
    async with db_engine.connect() as conn:
        used = set(
            (
                await conn.execute(
                    text("SELECT year FROM wrap_editions WHERE kind = 'mentor_letter'")
                )
            )
            .scalars()
            .all()
        )
    year = random.choice([y for y in range(2021, 2101) if y not in used])  # noqa: S311
    key = f"t_{uuid.uuid4().hex[:12]}"
    created = await call(
        db_engine,
        "create", "--key", key, "--kind", "mentor_letter", "--year", str(year),
        "--audience", "held_session", "--design", "v2",
        "--window-start", "2019-03-01", "--window-end", "2019-04-01",
    )  # fmt: skip
    assert created == EXIT_OK
    yield key
    async with db_engine.begin() as conn:
        await conn.execute(text("DELETE FROM wrap_editions WHERE key = :k"), {"k": key})


async def held_in_march(
    engine: AsyncEngine, *, reviewed: str | None = None, wednesdays: int = 1
) -> tuple[uuid.UUID, str]:
    """A mentor with one session held in March 2019, its mentee named
    something the report must never print; with ``reviewed``, the mentee's
    published review of them. ``wednesdays``: that many sessions, a week
    apart, so the week has a clear favourite day from 3."""
    mentee_name = f"Zeb{uuid.uuid4().hex[:6]}"
    async with engine.begin() as conn:
        mentor = await add_user(
            conn, f"wrap-report-{uuid.uuid4()}@example.test", first_name="Goodness",
            primary_role="mentor", timezone="Africa/Lagos",
            # Joined (and, with no approval on record, approved) in 2019: a
            # Founding Mentor in every edition year the fixture picks.
            created_at=dt.datetime(2019, 1, 2, tzinfo=dt.UTC),
        )  # fmt: skip
        mentee = await add_user(
            conn, f"wrap-report-{uuid.uuid4()}@example.test", first_name=mentee_name
        )
    for week in range(wednesdays):
        await add_session(
            engine, mentor, mentee=mentee, minutes=60,
            starts_at=dt.datetime(2019, 3, 6 + 7 * week, 10, tzinfo=dt.UTC),
        )  # fmt: skip
    if reviewed is not None:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO reviews (reviewed_by, reviewed_for, communication_rating, "
                    "knowledge_rating, practicality_rating, support_rating, valuable_rating, "
                    "overall_rating, nps_recommend_score, public_review, created_at) "
                    "VALUES (:by, :for_, 3, 3, 3, 3, 3, 5, 9, :w, :at)"
                ),
                {
                    "by": mentee,
                    "for_": mentor,
                    "w": reviewed,
                    "at": dt.datetime(2019, 3, 20, tzinfo=dt.UTC),
                },
            )
    return mentor, mentee_name


def content_file(letter: str, mentor: uuid.UUID, **entry: Any) -> dict[str, Any]:
    return {
        "edition": letter,
        "content_version": 3,
        "defaults": {
            "comparison": {"closing": "That is {comparison_count} lectures of your own."},
            "letter": ["To whom it may concern,", "I recommend {first_name}.", "Truly."],
            "ps": "P.S. {goals.sessions} sessions in 2027.",
            "carousel_post": "My letter: {profile_link}",
            "banner_body": "EduFurther wrote you a letter.",
        },
        "mentors": [
            {
                "mentor_id": str(mentor),
                **entry,
            }
        ],
    }


async def load(engine: AsyncEngine, tmp_path: Any, letter: str, raw: dict[str, Any]) -> int:
    path = tmp_path / "content.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return await call(engine, "load-content", "--edition", letter, "--file", str(path))
