"""Editing a degree from the owner's profile: what the form reads back and writes.

The profile editor prefills from `GET /users/{id}/education`, so the read must
carry what the write takes: `degree_level.id` for `degree_level_id`, and the
abbreviation the design picks ("MSc") in `degree_abbreviation` — never in the
legacy `degree_category`.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.helpers.api_writes import make_user, url

from conftest import api_token, bearer, execute_sql

pytestmark = [pytest.mark.db, pytest.mark.asyncio]


async def an_owner(engine: AsyncEngine, tag: str) -> tuple[UUID, dict[str, str]]:
    auth_id = uuid4()
    user_id = await make_user(engine, auth_id, f"edu-{tag}@example.com")
    return user_id, bearer(api_token(auth_id))


async def level_id(client: httpx.AsyncClient, slug: str) -> str:
    levels = (await client.get("/api/v1/catalog/degree-levels")).json()["data"]
    return next(str(level["id"]) for level in levels if level["code"] == slug)


async def only_entry(
    client: httpx.AsyncClient, user_id: UUID, headers: dict[str, str]
) -> dict[str, Any]:
    response = await client.get(url(user_id, "education"), headers=headers)
    assert response.status_code == 200, response.text
    (entry,) = response.json()["data"]
    return dict(entry)


async def test_the_abbreviation_is_saved_and_read_back_with_the_level_id(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    user_id, headers = await an_owner(db_engine, "save")
    masters = await level_id(api_client, "masters")

    created = await api_client.post(
        url(user_id, "education"),
        json={
            "school_name_raw": "University of Lagos",
            "degree_level_id": masters,
            "degree_abbreviation": "MSc",
        },
        headers=headers,
    )
    entry = await only_entry(api_client, user_id, headers)

    assert created.status_code == 201, created.text
    assert entry["degree_abbreviation"] == "MSc"
    assert entry["degree_level"]["id"] == masters
    assert entry["degree_level"]["code"] == "masters"
    assert entry["degree_category"] is None, "the label leaked into the legacy field"


@pytest.mark.parametrize("cleared", ["", None])
async def test_the_abbreviation_is_cleared_by_blank_or_null(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, cleared: str | None
) -> None:
    user_id, headers = await an_owner(db_engine, "clear-null" if cleared is None else "clear-blank")
    await api_client.post(
        url(user_id, "education"),
        json={"school_name_raw": "Makerere", "degree_abbreviation": "MBA"},
        headers=headers,
    )
    entry_id = (await only_entry(api_client, user_id, headers))["id"]

    response = await api_client.patch(
        url(user_id, f"education/{entry_id}"),
        json={"degree_abbreviation": cleared},
        headers=headers,
    )

    assert response.status_code in {200, 204}, response.text
    assert (await only_entry(api_client, user_id, headers))["degree_abbreviation"] is None


async def test_an_abbreviation_over_twenty_characters_is_refused(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    user_id, headers = await an_owner(db_engine, "long")

    response = await api_client.post(
        url(user_id, "education"),
        json={"school_name_raw": "Legon", "degree_abbreviation": "x" * 21},
        headers=headers,
    )

    assert response.status_code == 422, response.text
    assert any(e["pointer"] == "/degree_abbreviation" for e in response.json()["errors"])


async def test_twenty_characters_is_accepted(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    user_id, headers = await an_owner(db_engine, "twenty")

    response = await api_client.post(
        url(user_id, "education"),
        json={"school_name_raw": "Legon", "degree_abbreviation": "x" * 20},
        headers=headers,
    )

    assert response.status_code == 201, response.text


# --------------------------------------------------------------------------
# A level the client left out (decision 395)
# --------------------------------------------------------------------------


async def added(
    client: httpx.AsyncClient, user_id: UUID, headers: dict[str, str], **fields: Any
) -> dict[str, Any]:
    response = await client.post(
        url(user_id, "education"), json={"school_name_raw": "Legon", **fields}, headers=headers
    )
    assert response.status_code == 201, response.text
    return await only_entry(client, user_id, headers)


async def edited(
    client: httpx.AsyncClient, user_id: UUID, headers: dict[str, str], **fields: Any
) -> dict[str, Any]:
    entry_id = (await only_entry(client, user_id, headers))["id"]
    response = await client.patch(
        url(user_id, f"education/{entry_id}"), json=fields, headers=headers
    )
    assert response.status_code == 200, response.text
    return await only_entry(client, user_id, headers)


def code_of(entry: dict[str, Any]) -> str | None:
    level = entry["degree_level"]
    return None if level is None else str(level["code"])


@pytest.mark.parametrize(
    ("abbreviation", "level"),
    [("PhD", "doctorate"), ("Ph.D", "doctorate"), ("BSc", "bachelors"), ("mba", "masters")],
)
async def test_a_missing_level_is_read_from_the_abbreviation(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, abbreviation: str, level: str
) -> None:
    user_id, headers = await an_owner(db_engine, f"derive-{abbreviation.lower()}")

    entry = await added(api_client, user_id, headers, degree_abbreviation=abbreviation)

    assert code_of(entry) == level
    assert entry["degree_abbreviation"] == abbreviation, "what they typed is kept as typed"


async def test_an_unknown_abbreviation_leaves_the_level_empty(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    user_id, headers = await an_owner(db_engine, "unknown")

    assert code_of(await added(api_client, user_id, headers, degree_abbreviation="M.Litt")) is None


async def test_a_retired_level_is_never_filled_in(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    user_id, headers = await an_owner(db_engine, "retired")
    await execute_sql(
        db_engine, "UPDATE degree_levels SET is_active = false WHERE slug = 'doctorate'"
    )
    try:
        entry = await added(api_client, user_id, headers, degree_abbreviation="PhD")
    finally:
        await execute_sql(
            db_engine, "UPDATE degree_levels SET is_active = true WHERE slug = 'doctorate'"
        )

    assert code_of(entry) is None


async def test_a_level_the_person_chose_is_kept(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    user_id, headers = await an_owner(db_engine, "chosen")
    masters = await level_id(api_client, "masters")

    entry = await added(
        api_client, user_id, headers, degree_level_id=masters, degree_abbreviation="PhD"
    )
    assert code_of(entry) == "masters"

    # The level never came from the name, so a new name does not move it.
    assert code_of(await edited(api_client, user_id, headers, degree_abbreviation="BSc")) == (
        "masters"
    )


async def test_an_edit_that_names_the_degree_fills_the_level(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    user_id, headers = await an_owner(db_engine, "edit-fill")
    await added(api_client, user_id, headers)

    entry = await edited(api_client, user_id, headers, degree_abbreviation="PhD")

    assert code_of(entry) == "doctorate"


async def test_a_level_that_followed_the_old_name_follows_the_new_one(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    user_id, headers = await an_owner(db_engine, "edit-follow")
    assert code_of(await added(api_client, user_id, headers, degree_abbreviation="BSc")) == (
        "bachelors"
    )

    entry = await edited(api_client, user_id, headers, degree_abbreviation="PhD")

    assert code_of(entry) == "doctorate"


@pytest.mark.parametrize("level_too", [{}, {"degree_level_id": None}], ids=["absent", "null"])
async def test_a_level_that_followed_its_name_is_emptied_by_an_unknown_one(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, level_too: dict[str, None]
) -> None:
    user_id, headers = await an_owner(db_engine, f"edit-unknown-{len(level_too)}")
    await added(api_client, user_id, headers, degree_abbreviation="BSc")

    entry = await edited(api_client, user_id, headers, degree_abbreviation="M.Litt", **level_too)

    assert code_of(entry) is None


async def test_clearing_only_the_name_keeps_the_level(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    user_id, headers = await an_owner(db_engine, "edit-name-only")
    await added(api_client, user_id, headers, degree_abbreviation="PhD")

    entry = await edited(api_client, user_id, headers, degree_abbreviation=None)

    assert code_of(entry) == "doctorate"
    assert entry["degree_abbreviation"] is None


async def test_an_edit_sending_an_empty_level_keeps_the_one_its_name_gives(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    user_id, headers = await an_owner(db_engine, "edit-null")
    await added(api_client, user_id, headers, degree_abbreviation="PhD")

    entry = await edited(
        api_client, user_id, headers, degree_level_id=None, study_course="Biology education"
    )

    assert code_of(entry) == "doctorate"
    assert entry["study_course"] == "Biology education"


async def test_an_edit_can_clear_the_level_and_the_name_together(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    user_id, headers = await an_owner(db_engine, "edit-clear")
    await added(api_client, user_id, headers, degree_abbreviation="PhD")

    entry = await edited(
        api_client, user_id, headers, degree_level_id=None, degree_abbreviation=None
    )

    assert code_of(entry) is None


async def test_an_edit_that_touches_neither_leaves_the_level_alone(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    user_id, headers = await an_owner(db_engine, "edit-neither")
    masters = await level_id(api_client, "masters")
    await added(api_client, user_id, headers, degree_level_id=masters, degree_abbreviation="PhD")

    assert code_of(await edited(api_client, user_id, headers, study_course="Law")) == "masters"


async def test_nobody_elses_entry_is_filled(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    owner, headers = await an_owner(db_engine, "victim")
    stranger, theirs = await an_owner(db_engine, "stranger")
    entry = await added(api_client, owner, headers)

    response = await api_client.patch(
        url(stranger, f"education/{entry['id']}"),
        json={"degree_abbreviation": "PhD"},
        headers=theirs,
    )

    assert response.status_code == 404, response.text
    assert await only_entry(api_client, owner, headers) == entry
