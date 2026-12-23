"""What `test_intake_schema.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
from uuid import UUID, uuid4

import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import add_question, add_session_type, make_public_mentor

from conftest import add_user


async def add_option(engine: AsyncEngine, question: UUID, label: str = "Yes") -> UUID:
    async with engine.begin() as conn:
        return (
            await conn.execute(
                text(
                    "INSERT INTO session_type_question_options (question_id, option_text) "
                    "VALUES (:q, :o) RETURNING id"
                ),
                {"q": question, "o": label},
            )
        ).scalar_one()


async def add_session(engine: AsyncEngine, mentor: UUID, session_type: UUID) -> tuple[UUID, UUID]:
    """A booked session and its mentee. Returns `(session_id, mentee_id)`."""
    async with engine.begin() as conn:
        mentee = await add_user(
            conn,
            f"mentee-{uuid4()}@example.test",
            first_name="Mo",
            primary_role="mentee",
            timezone="Africa/Lagos",
        )
        session = (
            await conn.execute(
                text(
                    "INSERT INTO sessions "
                    "(mentor_id, mentee_id, session_type_id, starts_at, duration_minutes, status) "
                    "VALUES (:m, :e, :t, :s, 45, 'confirmed') RETURNING id"
                ),
                {
                    "m": mentor,
                    "e": mentee,
                    "t": session_type,
                    "s": dt.datetime.now(dt.UTC) + dt.timedelta(days=3),
                },
            )
        ).scalar_one()
    return session, mentee


async def add_submission(engine: AsyncEngine, session: UUID, mentee: UUID) -> UUID:
    async with engine.begin() as conn:
        return (
            await conn.execute(
                text(
                    "INSERT INTO intake_submissions (session_id, mentee_id) "
                    "VALUES (:s, :m) RETURNING id"
                ),
                {"s": session, "m": mentee},
            )
        ).scalar_one()


async def add_answer(
    engine: AsyncEngine, submission: UUID, question: UUID, **forms: object
) -> None:
    extra_columns = "".join(f", {key}" for key in forms)
    extra_values = "".join(f", :{key}" for key in forms)
    statement = (
        f"INSERT INTO intake_answers (submission_id, question_id{extra_columns}) "  # noqa: S608
        f"VALUES (:s, :q{extra_values})"
    )
    async with engine.begin() as conn:
        await conn.execute(text(statement), {"s": submission, "q": question, **forms})


@pytest_asyncio.fixture
async def form(db_engine: AsyncEngine) -> tuple[UUID, UUID, UUID]:
    """A mentor's offering, one question on it, and a booked session's submission.

    Returns `(session_type, question, submission)`.
    """
    mentor = await make_public_mentor(db_engine, f"intake-{uuid4().hex[:8]}")
    session_type = await add_session_type(db_engine, mentor)
    question, _ = await add_question(db_engine, session_type)
    session, mentee = await add_session(db_engine, mentor, session_type)
    submission = await add_submission(db_engine, session, mentee)
    return session_type, question, submission
