"""The admin Sessions page: the status tiles and the paged list (decision 388).

Each read gets the four authorization cases. The rest pins what the counts
hold, that each move chain is one row, each sort, the cursor, the search and
who cancelled. The suite shares one database, so every read is narrowed to a
mentor made for the test by `q`.
"""

from __future__ import annotations

import datetime as dt
import itertools
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import (
    add_session,
    add_session_type,
    admin_token,
    cancelled,
    ended_by,
    make_public_mentor,
    mentee_of,
)
from tests.integration.helpers.api_admin import make_user

from conftest import api_token, bearer

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

ADMIN = "/api/v1/admin"
READS = ["/sessions/summary", "/sessions"]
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


async def summary(client: httpx.AsyncClient, token: str, **params: str) -> Any:
    response = await client.get(f"{ADMIN}/sessions/summary", params=params, headers=bearer(token))
    assert response.status_code == 200, response.text
    return response.json()


async def page(client: httpx.AsyncClient, token: str, **params: str) -> Any:
    response = await client.get(f"{ADMIN}/sessions", params=params, headers=bearer(token))
    assert response.status_code == 200, response.text
    return response.json()


def ids(body: Any) -> list[str]:
    return [row["id"] for row in body["data"]]


# --------------------------------------------------------------------------
# Who may reach it
# --------------------------------------------------------------------------


@pytest.mark.parametrize("path", READS)
async def test_no_token_is_refused(api_client: httpx.AsyncClient, path: str) -> None:
    assert (await api_client.get(ADMIN + path)).status_code == 401


@pytest.mark.parametrize("path", READS)
@pytest.mark.parametrize("revoked", [False, True], ids=["no-grant", "revoked"])
async def test_a_caller_without_a_live_grant_gets_404(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, path: str, revoked: bool
) -> None:
    auth_id = uuid4()
    await make_user(
        db_engine,
        auth_id,
        f"nobody-{auth_id}@example.test",
        role="super_admin" if revoked else None,
        revoked=revoked,
    )

    response = await api_client.get(ADMIN + path, headers=bearer(api_token(auth_id)))

    assert response.status_code == 404


@pytest.mark.parametrize("path", READS)
async def test_every_live_grant_may_look(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, path: str
) -> None:
    token = await admin_token(db_engine, "limited_access")

    response = await api_client.get(ADMIN + path, headers=bearer(token))

    assert response.status_code == 200, response.text


# --------------------------------------------------------------------------
# The tiles
# --------------------------------------------------------------------------


async def test_the_summary_counts_every_status_and_the_two_notes(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    token = await admin_token(db_engine)
    mentor_id, tag = await mentor(db_engine)
    await booked(db_engine, mentor_id, "pending_mentor_approval", respond_in=dt.timedelta(hours=1))
    # Past its deadline and not yet swept: still to respond to, and soon.
    await booked(db_engine, mentor_id, "pending_mentor_approval", respond_in=-dt.timedelta(hours=1))
    await booked(db_engine, mentor_id, "pending_mentor_approval", respond_in=dt.timedelta(hours=5))
    await booked(db_engine, mentor_id, "pending_mentor_approval", respond_in=-dt.timedelta(hours=3))
    await booked(db_engine, mentor_id, "confirmed", starts_in=dt.timedelta(hours=3))
    await booked(db_engine, mentor_id, "confirmed", starts_in=dt.timedelta(days=3))
    await booked(db_engine, mentor_id, "completed", starts_in=-dt.timedelta(days=2))
    # A move: the old session is in no tile, the new one in its own.
    old = await booked(db_engine, mentor_id, "cancelled", starts_in=dt.timedelta(days=4))
    await booked(db_engine, mentor_id, "confirmed", starts_in=dt.timedelta(days=5), moved_from=old)

    body = await summary(api_client, token, q=tag)

    assert body == {
        "counts": {
            "pending_mentor_approval": 4,
            "confirmed": 3,
            "completed": 1,
            "cancelled": 0,
            "declined": 0,
            "expired": 0,
            "no_show": 0,
            "withdrawn": 0,
        },
        "total": 8,
        "respond_soon": 3,
        "starting_soon": 1,
    }


async def test_a_request_with_no_deadline_waits_on_its_start(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """A migrated request has no `respond_by`, and its deadline is its start
    (`pending_requests.request_deadline`): one starting in half an hour is to
    respond to soon, one starting in two days is not."""
    token = await admin_token(db_engine)
    mentor_id, tag = await mentor(db_engine)
    await booked(
        db_engine, mentor_id, "pending_mentor_approval", starts_in=dt.timedelta(minutes=30)
    )
    await booked(db_engine, mentor_id, "pending_mentor_approval", starts_in=dt.timedelta(days=2))

    body = await summary(api_client, token, q=tag)

    assert body["counts"]["pending_mentor_approval"] == 2
    assert body["respond_soon"] == 1


async def test_the_summary_follows_the_dates_inclusively(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    token = await admin_token(db_engine)
    mentor_id, tag = await mentor(db_engine)
    edge = await booked(db_engine, mentor_id, "completed", starts_in=-dt.timedelta(days=1))
    await booked(db_engine, mentor_id, "completed", starts_in=-dt.timedelta(days=10))
    async with db_engine.begin() as conn:
        starts = (
            await conn.execute(text("SELECT starts_at FROM sessions WHERE id = :s"), {"s": edge})
        ).scalar_one()

    body = await summary(
        api_client,
        token,
        q=tag,
        date_from=(starts - dt.timedelta(days=1)).isoformat(),
        date_to=starts.isoformat(),
    )

    assert body["total"] == 1
    assert body["counts"]["completed"] == 1


# --------------------------------------------------------------------------
# The list
# --------------------------------------------------------------------------


async def test_a_row_carries_the_people_and_the_booking(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    token = await admin_token(db_engine)
    mentor_id, tag = await mentor(db_engine)
    session_id = await booked(
        db_engine, mentor_id, "pending_mentor_approval", respond_in=dt.timedelta(hours=6)
    )
    mentee_id = await mentee_of(db_engine, session_id)

    [row] = (await page(api_client, token, q=tag))["data"]

    assert row["id"] == str(session_id)
    assert row["status"] == "pending_mentor_approval"
    assert row["session_type"]["name"] == "CV review"
    assert row["mentor"]["id"] == str(mentor_id)
    assert row["mentor"]["email"] == f"mentor-{tag}@example.test"
    assert row["mentor"]["first_name"] == "Ada"
    assert row["mentor"]["timezone"] == "Africa/Lagos"
    assert row["mentor"]["attendance_status"] == "pending"
    assert row["mentee"]["id"] == str(mentee_id)
    assert row["mentee"]["email"].startswith("mentee-")
    # No participant row for the mentee: we do not know yet.
    assert row["mentee"]["attendance_status"] == "pending"
    starts = dt.datetime.fromisoformat(row["starts_at"])
    assert dt.datetime.fromisoformat(row["ends_at"]) - starts == dt.timedelta(minutes=45)
    assert row["duration_minutes"] == 45
    assert dt.datetime.fromisoformat(row["respond_by"]) > NOW
    assert row["requested_at"] is not None
    assert row["rescheduled_from_session_id"] is None
    assert row["cancelled_by"] is None


async def test_a_moved_session_is_listed_once_as_its_latest(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    token = await admin_token(db_engine)
    mentor_id, tag = await mentor(db_engine)
    first = await booked(db_engine, mentor_id, "cancelled")
    second = await booked(db_engine, mentor_id, "withdrawn", moved_from=first)
    latest = await booked(db_engine, mentor_id, "confirmed", moved_from=second)

    assert ids(await page(api_client, token, q=tag)) == [str(latest)]
    # Any id in the chain finds the chain, as its latest session.
    for member in (first, second, latest):
        assert ids(await page(api_client, token, q=str(member))) == [str(latest)]
    [row] = (await page(api_client, token, q=str(first)))["data"]
    assert row["rescheduled_from_session_id"] == str(second)
    # An id that matches nothing finds nothing, not an error.
    assert ids(await page(api_client, token, q=str(uuid4()))) == []


async def test_the_search_finds_either_person_by_name_or_email(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    token = await admin_token(db_engine)
    mentor_id, _ = await mentor(db_engine)
    name = f"Zed{uuid4().hex[:8]}"
    async with db_engine.begin() as conn:
        mentee = (
            await conn.execute(
                text(
                    "INSERT INTO users (email, first_name, slug) VALUES (:e, :n, :s) RETURNING id"
                ),
                {"e": f"{name.lower()}@example.test", "n": name, "s": name.lower()},
            )
        ).scalar_one()
    session_id = await booked(db_engine, mentor_id, "confirmed", mentee=mentee)

    assert ids(await page(api_client, token, q=name.upper())) == [str(session_id)]
    assert ids(await page(api_client, token, q=f"{name.lower()}@example")) == [str(session_id)]


async def test_status_narrows_the_list(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    token = await admin_token(db_engine)
    mentor_id, tag = await mentor(db_engine)
    held = await booked(db_engine, mentor_id, "completed", starts_in=-dt.timedelta(days=1))
    await booked(db_engine, mentor_id, "confirmed")

    assert ids(await page(api_client, token, q=tag, status="completed")) == [str(held)]


@pytest.mark.parametrize(
    ("sort", "expected"),
    [
        ("newest_booking", ["c", "b", "a"]),
        ("oldest_booking", ["a", "b", "c"]),
        ("starts_soonest", ["b", "c", "a"]),
        # `a` waits on its deadline; `b` and `c` have none and wait on their start.
        ("waiting_longest", ["a", "b", "c"]),
    ],
)
async def test_each_sort_pages_through_every_row_once(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, sort: str, expected: list[str]
) -> None:
    token = await admin_token(db_engine)
    mentor_id, tag = await mentor(db_engine)
    made = {
        "a": await booked(
            db_engine,
            mentor_id,
            "pending_mentor_approval",
            starts_in=dt.timedelta(days=9),
            created_ago=dt.timedelta(days=3),
            respond_in=dt.timedelta(hours=1),
        ),
        "b": await booked(
            db_engine,
            mentor_id,
            "confirmed",
            starts_in=dt.timedelta(days=2),
            created_ago=dt.timedelta(days=2),
        ),
        "c": await booked(
            db_engine,
            mentor_id,
            "confirmed",
            starts_in=dt.timedelta(days=4),
            created_ago=dt.timedelta(days=1),
        ),
    }

    seen: list[str] = []
    cursor: str | None = None
    for _ in range(4):
        params = {"q": tag, "sort": sort, "limit": "1"} | ({"cursor": cursor} if cursor else {})
        body = await page(api_client, token, **params)
        seen += ids(body)
        cursor = body["next_cursor"]
        if cursor is None:
            break

    assert seen == [str(made[key]) for key in expected]


async def test_a_cursor_from_another_sort_is_refused(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    token = await admin_token(db_engine)
    mentor_id, tag = await mentor(db_engine)
    await booked(db_engine, mentor_id, "confirmed")
    await booked(db_engine, mentor_id, "confirmed")
    cursor = (await page(api_client, token, q=tag, limit="1"))["next_cursor"]
    assert cursor is not None

    response = await api_client.get(
        f"{ADMIN}/sessions",
        params={"q": tag, "limit": "1", "sort": "starts_soonest", "cursor": cursor},
        headers=bearer(token),
    )

    assert response.status_code == 422, response.text


@pytest.mark.parametrize("path", READS)
@pytest.mark.parametrize(
    "params",
    [
        {"date_from": "2026-12-15T00:00:00"},
        {"date_from": "2026-12-16T00:00:00+01:00", "date_to": "2026-12-15T00:00:00+01:00"},
    ],
    ids=["no-offset", "backwards"],
)
async def test_a_date_without_an_offset_or_a_backwards_range_is_refused(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, path: str, params: dict[str, str]
) -> None:
    token = await admin_token(db_engine)

    response = await api_client.get(ADMIN + path, params=params, headers=bearer(token))

    assert response.status_code == 422, response.text


@pytest.mark.parametrize(
    ("by", "kind", "expected"),
    [
        ("mentor", None, "mentor"),
        ("mentee", None, "mentee"),
        ("admin", None, "admin"),
        ("system", None, "system"),
        ("api", "api", "system"),
        # A person legacy could not name.
        ("nobody", "user", None),
    ],
)
async def test_who_cancelled(
    api_client: httpx.AsyncClient,
    db_engine: AsyncEngine,
    by: str,
    kind: str | None,
    expected: str | None,
) -> None:
    token = await admin_token(db_engine)
    mentor_id, tag = await mentor(db_engine)
    if by in ("mentor", "mentee", "admin", "system"):
        await cancelled(db_engine, mentor_id, by, days_ago=-3)
    else:
        session_id = await booked(db_engine, mentor_id, "cancelled")
        await ended_by(db_engine, session_id, None, "cancelled", kind=kind)

    [row] = (await page(api_client, token, q=tag))["data"]

    assert row["cancelled_by"] == expected
