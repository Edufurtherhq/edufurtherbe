"""The silent mentee bio draft (Onboarding v5 B6, decision 269).

Two halves. **Completion queues it**: a mentee's first completion publishes one
QStash callback with no delay, and nothing else does (a mentor, a retry, the
flag off, the assistant unconfigured). **The callback writes it**, and only into
an empty bio: the person's own words always win, including words typed while
the router was answering. The fakes stand on `app.state.scheduler` and
`app.state.writing_assistant`, the seams the code reads.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
from collections.abc import Callable
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text
from tests.integration.helpers.api_mentee_bio_draft import (
    BASE,
    DRAFT,
    PATH,
    Person,
    World,
    a_mentee,
    bio_of,
    deliver,
    signed,
    world,  # noqa: F401 - fixtures
)

from app.domain.enums import WritingAssistMode
from app.domain.writing_assist import (
    BACKGROUND_ATTEMPT,
    TASKS,
    AssistResult,
    Task,
)
from conftest import execute_sql

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

COMPLETION = "/api/v1/me/onboarding/completion"


@pytest.fixture
def logs(caplog: pytest.LogCaptureFixture) -> Any:
    """`caplog`, kept as the name the tests below read."""
    return caplog


# --------------------------------------------------------------------------
# Completion queues it
# --------------------------------------------------------------------------


async def test_a_mentees_first_completion_queues_one_draft_with_no_delay(world: World) -> None:  # noqa: F811
    person = await a_mentee(world.engine)
    before = dt.datetime.now(dt.UTC)

    response = await world.client.post(COMPLETION, headers=person.headers)

    assert response.status_code == 201, response.text
    assert len(world.scheduler.published) == 1
    published = world.scheduler.published[0]
    assert published["url"] == f"{BASE}{PATH}"
    assert published["body"] == {"user_id": str(person.id)}
    assert before <= published["at"] <= dt.datetime.now(dt.UTC)


async def test_a_retried_completion_queues_nothing_more(world: World) -> None:  # noqa: F811
    person = await a_mentee(world.engine)
    assert (await world.client.post(COMPLETION, headers=person.headers)).status_code == 201

    retry = await world.client.post(COMPLETION, headers=person.headers)

    assert retry.status_code == 200
    assert len(world.scheduler.published) == 1


async def test_a_retried_completion_queues_no_second_draft(world: World) -> None:  # noqa: F811
    """The draft belongs to the first completion, read under the user's row
    lock (decision 308), so a retry — which pays nothing and answers `200` —
    queues nothing more."""
    person = await a_mentee(world.engine)

    assert (await world.client.post(COMPLETION, headers=person.headers)).status_code == 201
    queued = len(world.scheduler.published)
    assert (await world.client.post(COMPLETION, headers=person.headers)).status_code == 200

    assert queued == 1
    assert len(world.scheduler.published) == queued


async def test_an_account_finished_before_queues_nothing(world: World) -> None:  # noqa: F811
    """Marked complete by the ETL: not their first completion, so it pays
    nothing (the 1st pays their level) and no bio appears."""
    person = await a_mentee(world.engine)
    await execute_sql(
        world.engine,
        "INSERT INTO user_onboarding (user_id, completed_at) "
        "VALUES (:u, now() - interval '90 days')",
        u=person.id,
    )

    assert (await world.client.post(COMPLETION, headers=person.headers)).status_code == 200
    assert world.scheduler.published == []


async def test_a_mentor_only_completion_queues_nothing(world: World) -> None:  # noqa: F811
    """A mentor with no goal is at credit level 0, so the completion pays
    nothing (`200`) and drafts nothing."""
    person = await a_mentee(world.engine, mentor=True, goal=False)

    assert (await world.client.post(COMPLETION, headers=person.headers)).status_code == 200
    assert world.scheduler.published == []


async def test_a_mentor_with_a_goal_queues_nothing(world: World) -> None:  # noqa: F811
    """Their bio is a mentor's public "about"; a mentee draft must not fill it."""
    person = await a_mentee(world.engine, mentor=True)

    assert (await world.client.post(COMPLETION, headers=person.headers)).status_code == 201
    assert world.scheduler.published == []


@pytest.mark.parametrize(
    "update",
    [{"mentee_bio_draft_enabled": False}, {"public_base_url": None}],
    ids=["flag-off", "no-callback-url"],
)
async def test_off_or_unaddressable_queues_nothing(world: World, update: dict[str, Any]) -> None:  # noqa: F811
    world.configure(**update)
    person = await a_mentee(world.engine)

    assert (await world.client.post(COMPLETION, headers=person.headers)).status_code == 201
    assert world.scheduler.published == []


async def test_an_unconfigured_assistant_queues_nothing(world: World) -> None:  # noqa: F811
    world.assistant.available = False
    person = await a_mentee(world.engine)

    assert (await world.client.post(COMPLETION, headers=person.headers)).status_code == 201
    assert world.scheduler.published == []


async def test_a_failed_publish_does_not_fail_completion(
    world: World,  # noqa: F811
    logs: pytest.LogCaptureFixture,
) -> None:
    world.scheduler.fails = True
    person = await a_mentee(world.engine)

    with logs.at_level(logging.WARNING):
        response = await world.client.post(COMPLETION, headers=person.headers)

    assert response.status_code == 201
    assert response.json()["completed_at"] is not None
    assert any(r.getMessage() == "mentee bio draft not queued" for r in logs.records)


# --------------------------------------------------------------------------
# The callback is QStash's alone
# --------------------------------------------------------------------------


async def test_an_unsigned_delivery_is_refused(world: World) -> None:  # noqa: F811
    person = await a_mentee(world.engine)
    body = json.dumps({"user_id": str(person.id)}).encode()

    response = await world.client.post(PATH, content=body)

    assert response.status_code == 401
    assert world.assistant.calls == []


@pytest.mark.parametrize(
    "headers",
    [
        lambda body: signed(body, key="somebody-elses-signing-key-for-these-tests"),
        lambda _body: signed(b'{"user_id": "someone else"}'),
        lambda body: signed(body, path="/api/v1/callbacks/reminders"),
    ],
    ids=["wrong-key", "wrong-body", "wrong-endpoint"],
)
async def test_a_badly_signed_delivery_is_refused(
    world: World,  # noqa: F811
    headers: Callable[[bytes], dict[str, str]],
) -> None:
    person = await a_mentee(world.engine)
    body = json.dumps({"user_id": str(person.id)}).encode()

    response = await world.client.post(PATH, content=body, headers=headers(body))

    assert response.status_code == 401
    assert world.assistant.calls == []
    assert (await bio_of(world.engine, person))["about_me"] is None


async def test_an_unconfigured_verifier_refuses_everything(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refused by the configuration check itself: with the signature check
    stubbed to accept anything, no key still means no entry."""
    monkeypatch.setattr("app.api.deps.jobs.verify_callback", lambda **_: None)
    world.configure(qstash_current_signing_key=None)
    person = await a_mentee(world.engine)

    assert (await deliver(world, person)).status_code == 401
    assert world.assistant.calls == []


@pytest.mark.parametrize(
    "payload",
    [{"user_id": "not-a-uuid"}, {}, {"user_id": 1}, {"user_id": str(uuid4()), "kind": "t12"}],
)
async def test_a_signed_body_that_is_not_a_draft_request_is_422(
    world: World,  # noqa: F811
    payload: dict[str, Any],
) -> None:
    body = json.dumps(payload).encode()

    response = await world.client.post(PATH, content=body, headers=signed(body))

    assert response.status_code == 422
    assert world.assistant.calls == []


# --------------------------------------------------------------------------
# The callback drafts only into an empty bio
# --------------------------------------------------------------------------


async def test_an_empty_bio_is_drafted_and_saved_with_its_provenance(
    world: World,  # noqa: F811
    logs: pytest.LogCaptureFixture,
) -> None:
    person = await a_mentee(world.engine)

    with logs.at_level(logging.INFO):
        response = await deliver(world, person)

    assert response.status_code == 200, response.text
    assert response.json() == {"drafted": True}
    bio = await bio_of(world.engine, person)
    assert bio["about_me"] == DRAFT
    assert bio["about_me_drafted_at"] is not None
    assert bio["about_me_prompt_version"] == "bio_draft-v1"
    lines = [r for r in logs.records if r.getMessage() == "mentee bio draft"]
    assert [r.outcome for r in lines] == ["drafted"]  # type: ignore[attr-defined]
    assert all(DRAFT not in str(vars(r)) for r in logs.records)


async def test_the_router_is_sent_a_mentee_draft_of_answers_only(world: World) -> None:  # noqa: F811
    person = await a_mentee(world.engine)

    await deliver(world, person)

    [call] = world.assistant.calls
    assert call.task == "bio_draft"
    assert call.source_data["role"] == "mentee"
    assert call.source_data["attempt"] == BACKGROUND_ATTEMPT
    assert call.source_data["field_of_study"] == "Computer Science"
    assert call.source_data["help_areas"]
    sent = json.dumps(call.source_data)
    for identity in (str(person.id), person.email, "Adaeze", "Okonkwo"):
        assert identity not in sent
    assert str(person.id) not in call.relation_id


async def test_a_background_draft_is_not_counted_against_the_person(world: World) -> None:  # noqa: F811
    person = await a_mentee(world.engine)

    await deliver(world, person)

    async with world.engine.connect() as conn:
        rows = (
            await conn.execute(
                text("SELECT count(*) FROM writing_assist_requests WHERE user_id = :u"),
                {"u": person.id},
            )
        ).scalar()
    assert rows == 0


async def test_a_whitespace_bio_counts_as_empty(world: World) -> None:  # noqa: F811
    person = await a_mentee(world.engine, about_me="   ")

    assert (await deliver(world, person)).json() == {"drafted": True}
    assert (await bio_of(world.engine, person))["about_me"] == DRAFT


async def test_a_written_bio_is_never_touched(world: World) -> None:  # noqa: F811
    person = await a_mentee(world.engine, about_me="My own words.")

    response = await deliver(world, person)

    assert response.json() == {"drafted": False}
    assert world.assistant.calls == []
    assert (await bio_of(world.engine, person))["about_me"] == "My own words."


async def test_a_bio_already_drafted_is_never_redrafted(world: World) -> None:  # noqa: F811
    """Provenance set over an empty text still means a draft happened."""
    person = await a_mentee(world.engine)
    await execute_sql(
        world.engine,
        "UPDATE user_profiles SET about_me = '', about_me_drafted_at = now(), "
        "about_me_prompt_version = 'bio_draft-v1' WHERE user_id = :u",
        u=person.id,
    )

    assert (await deliver(world, person)).json() == {"drafted": False}
    assert world.assistant.calls == []


async def test_a_goal_gone_is_no_draft(world: World) -> None:  # noqa: F811
    person = await a_mentee(world.engine)
    await execute_sql(world.engine, "DELETE FROM mentee_goals WHERE user_id = :u", u=person.id)

    assert (await deliver(world, person)).json() == {"drafted": False}
    assert world.assistant.calls == []


async def test_a_mentor_profile_since_is_no_draft(world: World) -> None:  # noqa: F811
    person = await a_mentee(world.engine)
    await execute_sql(
        world.engine,
        "INSERT INTO mentor_profiles (user_id, headline) VALUES (:u, 'Mentor')",
        u=person.id,
    )

    assert (await deliver(world, person)).json() == {"drafted": False}
    assert world.assistant.calls == []


async def test_a_deleted_account_is_no_draft(world: World) -> None:  # noqa: F811
    person = await a_mentee(world.engine)
    await execute_sql(
        world.engine, "UPDATE users SET deleted_at = now() WHERE id = :u", u=person.id
    )

    assert (await deliver(world, person)).json() == {"drafted": False}
    assert world.assistant.calls == []


async def test_an_unknown_user_is_no_draft(world: World) -> None:  # noqa: F811
    ghost = Person(uuid4(), "ghost@example.test", {})

    assert (await deliver(world, ghost)).json() == {"drafted": False}
    assert world.assistant.calls == []


async def test_switched_off_since_queueing_is_no_draft(world: World) -> None:  # noqa: F811
    world.configure(mentee_bio_draft_enabled=False)
    person = await a_mentee(world.engine)

    assert (await deliver(world, person)).json() == {"drafted": False}
    assert world.assistant.calls == []


async def test_an_assistant_unconfigured_since_is_no_draft(world: World) -> None:  # noqa: F811
    world.assistant.available = False
    person = await a_mentee(world.engine)

    assert (await deliver(world, person)).json() == {"drafted": False}
    assert world.assistant.calls == []


async def test_a_person_typing_during_the_call_wins(world: World) -> None:  # noqa: F811
    person = await a_mentee(world.engine)
    loop = asyncio.get_running_loop()

    def type_a_bio() -> None:
        asyncio.run_coroutine_threadsafe(
            execute_sql(
                world.engine,
                "UPDATE user_profiles SET about_me = 'Typed just now.' WHERE user_id = :u",
                u=person.id,
            ),
            loop,
        ).result(timeout=10)

    world.assistant.during = type_a_bio

    response = await deliver(world, person)

    assert response.status_code == 200
    assert response.json() == {"drafted": False}
    bio = await bio_of(world.engine, person)
    assert bio["about_me"] == "Typed just now."
    assert bio["about_me_drafted_at"] is None


async def test_a_mentor_profile_made_during_the_call_gets_no_bio(world: World) -> None:  # noqa: F811
    """The draft is owed only to someone with no mentor profile, re-checked by
    the save: a mentor's About is theirs."""
    person = await a_mentee(world.engine)
    loop = asyncio.get_running_loop()

    def become_a_mentor() -> None:
        asyncio.run_coroutine_threadsafe(
            execute_sql(
                world.engine,
                "INSERT INTO mentor_profiles (user_id, headline) VALUES (:u, 'Mentor')",
                u=person.id,
            ),
            loop,
        ).result(timeout=10)

    world.assistant.during = become_a_mentor

    assert (await deliver(world, person)).json() == {"drafted": False}
    assert (await bio_of(world.engine, person))["about_me"] is None


async def test_an_account_deleted_during_the_call_gets_no_bio(world: World) -> None:  # noqa: F811
    person = await a_mentee(world.engine)
    loop = asyncio.get_running_loop()

    def delete_the_account() -> None:
        asyncio.run_coroutine_threadsafe(
            execute_sql(
                world.engine, "UPDATE users SET deleted_at = now() WHERE id = :u", u=person.id
            ),
            loop,
        ).result(timeout=10)

    world.assistant.during = delete_the_account

    assert (await deliver(world, person)).json() == {"drafted": False}
    assert (await bio_of(world.engine, person))["about_me"] is None


@pytest.mark.parametrize(
    "reply",
    [
        None,
        AssistResult(text="   ", prompt_version="bio_draft-v1"),
        AssistResult(text="Fine.", prompt_version="summary-v1"),
    ],
    ids=["no-answer", "empty-text", "unknown-version"],
)
async def test_no_usable_answer_leaves_the_bio_empty_and_stops_qstash(
    world: World,  # noqa: F811
    reply: AssistResult | None,
    logs: pytest.LogCaptureFixture,
) -> None:
    """`None` is every no-result: review, budget, provider down, timeout, a
    config refusal. The client already retried what was transient."""
    world.assistant.reply = reply
    person = await a_mentee(world.engine)

    with logs.at_level(logging.INFO):
        response = await deliver(world, person)

    assert response.status_code == 200
    assert response.json() == {"drafted": False}
    assert (await bio_of(world.engine, person))["about_me"] is None
    lines = [r for r in logs.records if r.getMessage() == "mentee bio draft"]
    assert [r.outcome for r in lines] == ["no_answer"]  # type: ignore[attr-defined]


async def test_a_body_over_the_tasks_cap_is_not_sent(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(TASKS, WritingAssistMode.DRAFT, Task("bio_draft", max_source_bytes=40))
    person = await a_mentee(world.engine)

    assert (await deliver(world, person)).json() == {"drafted": False}
    assert world.assistant.calls == []


async def test_a_redelivery_does_not_draft_twice(world: World) -> None:  # noqa: F811
    person = await a_mentee(world.engine)

    first, second = await deliver(world, person), await deliver(world, person)

    assert first.json() == {"drafted": True}
    assert second.json() == {"drafted": False}
    assert len(world.assistant.calls) == 1


async def test_a_redelivery_after_no_answer_resends_the_same_key(world: World) -> None:  # noqa: F811
    """So the router replays rather than spends twice."""
    world.assistant.reply = None
    person = await a_mentee(world.engine)

    await deliver(world, person)
    await deliver(world, person)

    first, second = world.assistant.calls
    assert first.idempotency_key == second.idempotency_key
    assert first.relation_id == second.relation_id


async def test_the_background_key_is_not_a_press_key(world: World) -> None:  # noqa: F811
    person = await a_mentee(world.engine)
    world.configure(writing_assist_enabled=True)
    world.assistant.reply = None

    await deliver(world, person)
    await world.client.post(
        "/api/v1/me/writing-assist",
        json={"field": "mentee_bio", "mode": "draft"},
        headers=person.headers,
    )

    background, press = world.assistant.calls
    assert background.idempotency_key != press.idempotency_key
