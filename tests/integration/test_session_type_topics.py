"""A session type covers up to three service offerings (Session Types #9).

Owner decision, 2026-09-28: "yes, several, up to 3". The set lives in
`session_type_offerings`. The single read field and the `service_offering_id`
write were removed from the API in #274 (they only ever repeated the first of
the set); the legacy column stays, dual-written, until its contract step.
"""

from __future__ import annotations

from uuid import UUID

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import add_availability
from tests.integration.helpers.api_me_session_type_writes import URL, as_mentor, body

from conftest import api_token, bearer

pytestmark = [pytest.mark.db, pytest.mark.anyio]

TESTS, DOCS, INTERVIEW, SCHOLARSHIPS = (
    "test-preparation",
    "document-preparation",
    "interview-preparation",
    "scholarships-financial-aid",
)


async def offering_ids(engine: AsyncEngine) -> dict[str, str]:
    async with engine.begin() as conn:
        rows = await conn.execute(text("SELECT slug, id FROM service_offerings"))
        return {row.slug: str(row.id) for row in rows}


async def own(client: httpx.AsyncClient, auth: UUID, type_id: str) -> dict[str, object]:
    rows = (await client.get(URL, headers=bearer(api_token(auth)))).json()["data"]
    return next(row for row in rows if row["id"] == type_id)


def codes(row: dict[str, object]) -> list[str]:
    return [o["code"] for o in row["service_offerings"]]  # type: ignore[attr-defined,index]


async def test_a_type_can_cover_several_offerings_in_order(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    _, auth = await as_mentor(db_engine, "topics-many")
    ids = await offering_ids(db_engine)

    created = await api_client.post(
        URL,
        json=body(service_offering_ids=[ids[DOCS], ids[SCHOLARSHIPS], ids[TESTS]]),
        headers=bearer(api_token(auth)),
    )
    row = await own(api_client, auth, created.json()["id"])

    assert created.status_code == 201
    assert codes(row) == [DOCS, SCHOLARSHIPS, TESTS]


async def test_the_public_read_carries_the_set_too(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor, auth = await as_mentor(db_engine, "topics-public")
    await add_availability(db_engine, mentor)
    ids = await offering_ids(db_engine)
    created = (
        await api_client.post(
            URL,
            json=body(service_offering_ids=[ids[INTERVIEW], ids[DOCS]]),
            headers=bearer(api_token(auth)),
        )
    ).json()

    public = (await api_client.get(f"/api/v1/users/{mentor}/session-types")).json()["data"]
    (row,) = [t for t in public if t["id"] == created["id"]]

    assert codes(row) == [INTERVIEW, DOCS]
    assert row["service_offerings"][0]["code"] == INTERVIEW


async def test_the_removed_single_field_is_refused_not_ignored(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """**Refused, naming the list**, rather than silently dropped: a client still
    sending it would otherwise create an unclassified type and believe it had
    classified it (#274)."""
    mentor, auth = await as_mentor(db_engine, "topics-legacy")
    ids = await offering_ids(db_engine)

    response = await api_client.post(
        URL, json=body(service_offering_id=ids[TESTS]), headers=bearer(api_token(auth))
    )

    assert response.status_code == 422, response.text
    # Pointing at the field, so a form can mark it, and naming what replaces it.
    assert [e["pointer"] for e in response.json()["errors"]] == ["/service_offering_id"]
    assert "service_offering_ids" in response.text
    async with db_engine.begin() as conn:
        written = await conn.execute(
            text("SELECT count(*) FROM session_types WHERE mentor_user_id = :u"), {"u": mentor}
        )
    assert written.scalar_one() == 0


async def test_an_unclassified_type_has_an_empty_set(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    _, auth = await as_mentor(db_engine, "topics-none")

    created = (await api_client.post(URL, json=body(), headers=bearer(api_token(auth)))).json()
    row = await own(api_client, auth, created["id"])

    assert row["service_offerings"] == []


@pytest.mark.parametrize(
    "case",
    ["four", "duplicate", "unknown", "single-field"],
)
async def test_a_bad_set_is_refused(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, case: str
) -> None:
    mentor, auth = await as_mentor(db_engine, f"topics-bad-{case}")
    ids = await offering_ids(db_engine)
    payload = {
        "four": body(
            service_offering_ids=[ids[TESTS], ids[DOCS], ids[INTERVIEW], ids[SCHOLARSHIPS]]
        ),
        "duplicate": body(service_offering_ids=[ids[TESTS], ids[TESTS]]),
        "unknown": body(service_offering_ids=["019ffbe6-8cfc-759b-aaf9-bb480b8c29ad"]),
        "single-field": body(service_offering_ids=[ids[TESTS]], service_offering_id=ids[DOCS]),
    }[case]

    response = await api_client.post(URL, json=payload, headers=bearer(api_token(auth)))

    assert response.status_code == 422, response.text
    async with db_engine.begin() as conn:
        written = await conn.execute(
            text("SELECT count(*) FROM session_types WHERE mentor_user_id = :u"), {"u": mentor}
        )
    assert written.scalar_one() == 0


async def test_a_retired_offering_cannot_be_chosen(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    _, auth = await as_mentor(db_engine, "topics-retired")
    ids = await offering_ids(db_engine)
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE service_offerings SET is_active = false WHERE slug = :s"), {"s": DOCS}
        )

    response = await api_client.post(
        URL, json=body(service_offering_ids=[ids[DOCS]]), headers=bearer(api_token(auth))
    )

    assert response.status_code == 422


async def test_patching_replaces_the_set_and_empty_clears_it(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    _, auth = await as_mentor(db_engine, "topics-patch")
    ids = await offering_ids(db_engine)
    headers = bearer(api_token(auth))
    created = (
        await api_client.post(URL, json=body(service_offering_ids=[ids[TESTS]]), headers=headers)
    ).json()
    path = f"{URL}/{created['id']}"

    await api_client.patch(
        path, json={"service_offering_ids": [ids[INTERVIEW], ids[TESTS]]}, headers=headers
    )
    replaced = await own(api_client, auth, created["id"])
    await api_client.patch(path, json={"service_offering_ids": []}, headers=headers)
    cleared = await own(api_client, auth, created["id"])

    assert codes(replaced) == [INTERVIEW, TESTS]
    assert replaced["service_offerings"][0]["code"] == INTERVIEW  # type: ignore[index]
    assert cleared["service_offerings"] == []


async def test_patching_the_removed_single_field_is_refused(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    _, auth = await as_mentor(db_engine, "topics-patch-legacy")
    ids = await offering_ids(db_engine)
    headers = bearer(api_token(auth))
    created = (
        await api_client.post(
            URL, json=body(service_offering_ids=[ids[TESTS], ids[DOCS]]), headers=headers
        )
    ).json()

    refused = await api_client.patch(
        f"{URL}/{created['id']}", json={"service_offering_id": ids[INTERVIEW]}, headers=headers
    )

    assert refused.status_code == 422, refused.text
    assert [e["pointer"] for e in refused.json()["errors"]] == ["/service_offering_id"]
    assert codes(await own(api_client, auth, created["id"])) == [TESTS, DOCS]


async def test_a_patch_that_leaves_the_set_out_keeps_it(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    _, auth = await as_mentor(db_engine, "topics-keep")
    ids = await offering_ids(db_engine)
    headers = bearer(api_token(auth))
    created = (
        await api_client.post(
            URL, json=body(service_offering_ids=[ids[TESTS], ids[DOCS]]), headers=headers
        )
    ).json()

    await api_client.patch(f"{URL}/{created['id']}", json={"name": "Renamed"}, headers=headers)

    assert codes(await own(api_client, auth, created["id"])) == [TESTS, DOCS]
