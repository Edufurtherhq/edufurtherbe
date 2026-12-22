"""What `test_api_mentee_bio_draft.py` shares with other test modules."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.scheduler_fakes import FakeScheduler

from app.domain.writing_assist import (
    AssistCall,
    AssistResult,
)
from conftest import add_user, api_token, bearer, give_mentee_answers

PATH = "/api/v1/callbacks/bio-drafts"


BASE = "https://api.example.test"


SIGNING_KEY = "not-a-real-signing-key-for-local-tests"


DRAFT = "A curious student from Nigeria, aiming for Canada."


@dataclass
class FakeAssistant:
    reply: AssistResult | None = field(
        default_factory=lambda: AssistResult(text=f"  {DRAFT}  ", prompt_version="bio_draft-v1")
    )
    available: bool = True
    calls: list[AssistCall] = field(default_factory=list)
    #: Runs inside the call, as a person typing while the router answers would.
    during: Callable[[], None] | None = None

    def run(self, call: AssistCall) -> AssistResult | None:
        self.calls.append(call)
        if self.during is not None:
            self.during()
        return self.reply


@dataclass
class World:
    client: httpx.AsyncClient
    engine: AsyncEngine
    scheduler: FakeScheduler
    assistant: FakeAssistant
    app: Any

    def configure(self, **update: Any) -> None:
        self.app.state.settings = self.app.state.settings.model_copy(update=update)


@pytest.fixture
def world(db_engine: AsyncEngine, api_client: httpx.AsyncClient) -> World:
    app = api_client._transport.app  # type: ignore[attr-defined]
    scheduler, assistant = FakeScheduler(), FakeAssistant()
    app.state.scheduler = scheduler
    app.state.writing_assistant = assistant
    built = World(api_client, db_engine, scheduler, assistant, app)
    built.configure(
        mentee_bio_draft_enabled=True,
        public_base_url=BASE,
        qstash_current_signing_key=SecretStr(SIGNING_KEY),
    )
    return built


@dataclass
class Person:
    id: UUID
    email: str
    headers: dict[str, str]


async def a_mentee(
    engine: AsyncEngine, *, about_me: str | None = None, mentor: bool = False, goal: bool = True
) -> Person:
    auth_id = uuid4()
    email = f"bio-{uuid4().hex[:8]}@example.test"
    async with engine.begin() as conn:
        user_id = await add_user(
            conn,
            email,
            auth_id=auth_id,
            first_name="Adaeze",
            last_name="Okonkwo",
            primary_role="mentee",
            timezone="UTC",
        )
        await conn.execute(
            text("INSERT INTO user_profiles (user_id, about_me) VALUES (:u, :a)"),
            {"u": user_id, "a": about_me},
        )
        if goal:
            await conn.execute(
                text("INSERT INTO mentee_goals (user_id) VALUES (:u)"), {"u": user_id}
            )
            await give_mentee_answers(conn, user_id)
        if mentor:
            await conn.execute(
                text("INSERT INTO mentor_profiles (user_id, headline) VALUES (:u, 'Mentor')"),
                {"u": user_id},
            )
    return Person(UUID(str(user_id)), email, bearer(api_token(auth_id)))


async def bio_of(engine: AsyncEngine, person: Person) -> dict[str, Any]:
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT about_me, about_me_drafted_at, about_me_prompt_version "
                    "FROM user_profiles WHERE user_id = :u"
                ),
                {"u": person.id},
            )
        ).one()
    return dict(row._mapping)


async def run_sql(engine: AsyncEngine, sql: str, **params: object) -> None:
    async with engine.begin() as conn:
        await conn.execute(text(sql), params)


def signed(body: bytes, *, key: str = SIGNING_KEY, path: str = PATH) -> dict[str, str]:
    now = dt.datetime.now(dt.UTC)
    token = jwt.encode(
        {
            "iss": "Upstash",
            "sub": f"{BASE}{path}",
            "exp": int((now + dt.timedelta(minutes=5)).timestamp()),
            "nbf": int(now.timestamp()),
            "body": base64.urlsafe_b64encode(hashlib.sha256(body).digest()).decode(),
        },
        key,
        algorithm="HS256",
    )
    return {"Upstash-Signature": token, "Content-Type": "application/json"}


async def deliver(world: World, person: Person) -> httpx.Response:
    body = json.dumps({"user_id": str(person.id)}).encode()
    return await world.client.post(PATH, content=body, headers=signed(body))
