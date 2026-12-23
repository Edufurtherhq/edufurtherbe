"""The admin Sessions drawer: one session in full (decision 389).

The four authorization cases and the unknown id, then what the drawer adds to
the list's row: the booking, the intake, each party's time in the room and
missed reason, and the timeline across the whole move chain.
"""

from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import add_question, admin_token, mentee_of
from tests.integration.helpers.api_admin import make_user
from tests.integration.helpers.api_admin_sessions import ADMIN, NOW, booked, mentor, page
from tests.integration.helpers.intake_schema import add_answer, add_submission

from conftest import api_token, bearer

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

T0 = NOW - dt.timedelta(days=2)


def at(minutes: float) -> dt.datetime:
    return T0 + dt.timedelta(minutes=minutes)


async def drawer(client: httpx.AsyncClient, token: str, session_id: UUID) -> Any:
    response = await client.get(f"{ADMIN}/sessions/{session_id}", headers=bearer(token))
    assert response.status_code == 200, response.text
    return response.json()


async def event(
    engine: AsyncEngine,
    session_id: UUID,
    from_status: str | None,
    to_status: str,
    when: dt.datetime,
    *,
    actor: UUID | None = None,
    kind: str = "user",
    reason: str | None = None,
    note: str | None = None,
) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO session_events (session_id, from_status, to_status, actor_id, "
                "actor_type, reason_code, reason_text, created_at) "
                "VALUES (:s, :f, :t, :a, :k, :r, :n, :at)"
            ),
            {
                "s": session_id,
                "f": from_status,
                "t": to_status,
                "a": actor,
                "k": kind,
                "r": reason,
                "n": note,
                "at": when,
            },
        )


async def participant(
    engine: AsyncEngine, session_id: UUID, role: str, *, joined: float, left: float | None
) -> UUID:
    """The ``role`` party's row, joined and left at minutes after `T0`."""
    async with engine.begin() as conn:
        return (
            await conn.execute(
                text(
                    "INSERT INTO session_participants (session_id, user_id, role, "
                    "attendance_status, joined_at, in_room_at, left_at) "
                    "SELECT s.id, CASE WHEN :r = 'mentor' THEN s.mentor_id ELSE s.mentee_id END, "
                    ":r, 'attended', :j, :j, :l FROM sessions s WHERE s.id = :s "
                    "ON CONFLICT (session_id, user_id) DO UPDATE SET joined_at = :j, "
                    "in_room_at = :j, left_at = :l RETURNING id"
                ),
                {"s": session_id, "r": role, "j": at(joined), "l": at(left) if left else None},
            )
        ).scalar_one()


async def stay(engine: AsyncEngine, row: UUID, joined: float, left: float | None) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO session_room_stays (participant_id, provider_session_id, "
                "joined_at, left_at) VALUES (:p, :k, :j, :l)"
            ),
            {"p": row, "k": uuid4().hex, "j": at(joined), "l": at(left) if left else None},
        )


async def missed(engine: AsyncEngine, session_id: UUID, user: UUID, when: dt.datetime) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO session_missed_reasons (session_id, user_id, reason, note, "
                "created_at) VALUES (:s, :u, 'forgot', 'Slept through it', :at)"
            ),
            {"s": session_id, "u": user, "at": when},
        )


# --------------------------------------------------------------------------
# Who may reach it
# --------------------------------------------------------------------------


async def test_no_token_is_refused(api_client: httpx.AsyncClient) -> None:
    assert (await api_client.get(f"{ADMIN}/sessions/{uuid4()}")).status_code == 401


@pytest.mark.parametrize("revoked", [False, True], ids=["no-grant", "revoked"])
async def test_a_caller_without_a_live_grant_gets_404(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, revoked: bool
) -> None:
    made, _ = await mentor(db_engine)
    session_id = await booked(db_engine, made, "confirmed")
    auth_id = uuid4()
    await make_user(
        db_engine,
        auth_id,
        f"nobody-{auth_id}@example.test",
        role="super_admin" if revoked else None,
        revoked=revoked,
    )

    response = await api_client.get(
        f"{ADMIN}/sessions/{session_id}", headers=bearer(api_token(auth_id))
    )

    assert response.status_code == 404


async def test_every_live_grant_may_look(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    made, _ = await mentor(db_engine)
    session_id = await booked(db_engine, made, "confirmed")

    body = await drawer(api_client, await admin_token(db_engine, "limited_access"), session_id)

    assert body["id"] == str(session_id)


async def test_an_unknown_id_is_404(api_client: httpx.AsyncClient, db_engine: AsyncEngine) -> None:
    token = await admin_token(db_engine)

    response = await api_client.get(f"{ADMIN}/sessions/{uuid4()}", headers=bearer(token))

    assert response.status_code == 404


# --------------------------------------------------------------------------
# The session
# --------------------------------------------------------------------------


async def test_the_drawer_is_the_list_row_and_the_booking(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    made, tag = await mentor(db_engine)
    session_id = await booked(db_engine, made, "completed")
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE sessions SET topic = 'Masters in Germany', "
                "booking_message = 'I have my offer', measured_minutes = 41 WHERE id = :s"
            ),
            {"s": session_id},
        )
    token = await admin_token(db_engine)

    body = await drawer(api_client, token, session_id)
    (row,) = (await page(api_client, token, q=tag))["data"]

    assert {key: body[key] for key in row if key not in ("mentee", "mentor")} == {
        key: value for key, value in row.items() if key not in ("mentee", "mentor")
    }
    for side in ("mentee", "mentor"):
        assert {key: body[side][key] for key in row[side]} == row[side]
    assert (body["topic"], body["booking_message"], body["measured_minutes"]) == (
        "Masters in Germany",
        "I have my offer",
        41,
    )


async def test_the_intake_is_the_mentors_own_read(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    made, _ = await mentor(db_engine)
    session_id = await booked(db_engine, made, "confirmed")
    async with db_engine.begin() as conn:
        offering = (
            await conn.execute(
                text("SELECT session_type_id FROM sessions WHERE id = :s"), {"s": session_id}
            )
        ).scalar_one()
    question, _ = await add_question(db_engine, offering, "What do you want to cover?")
    submission = await add_submission(db_engine, session_id, await mentee_of(db_engine, session_id))
    await add_answer(db_engine, submission, question, answer_text="My statement of purpose")

    body = await drawer(api_client, await admin_token(db_engine), session_id)

    (answer,) = body["answers"]
    assert (answer["question_id"], answer["text"]) == (str(question), "My statement of purpose")


async def test_each_party_reads_their_time_in_the_room(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    made, _ = await mentor(db_engine)
    session_id = await booked(db_engine, made, "completed", starts_in=dt.timedelta(days=-2))
    mentee_row = await participant(db_engine, session_id, "mentee", joined=0, left=50)
    # 0-30 and an overlapping rejoin 20-40 is 40 minutes, the later 45-50 makes
    # 45; a stay still open has no length yet.
    for joined, left in ((0, 30), (20, 40), (45, 50), (55, None)):
        await stay(db_engine, mentee_row, joined, left)
    await participant(db_engine, session_id, "mentor", joined=1, left=None)

    body = await drawer(api_client, await admin_token(db_engine), session_id)

    mentee, mentor_ = body["mentee"], body["mentor"]
    assert mentee["time_in_room_minutes"] == 45
    assert dt.datetime.fromisoformat(mentee["left_at"]) == at(50)
    assert dt.datetime.fromisoformat(mentee["joined_at"]) == at(0)
    # The mentor joined but no stay is recorded (not on Daily): null, not 0.
    assert (mentor_["time_in_room_minutes"], mentor_["left_at"]) == (None, None)
    assert dt.datetime.fromisoformat(mentor_["joined_at"]) == at(1)


async def test_a_party_reads_their_own_missed_reason(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    made, _ = await mentor(db_engine)
    session_id = await booked(db_engine, made, "no_show", starts_in=dt.timedelta(days=-2))
    mentee = await mentee_of(db_engine, session_id)
    await missed(db_engine, session_id, mentee, at(90))

    body = await drawer(api_client, await admin_token(db_engine), session_id)

    assert body["mentee"]["missed_reason"] == {
        "reason": "forgot",
        "note": "Slept through it",
        "created_at": body["mentee"]["missed_reason"]["created_at"],
    }
    assert dt.datetime.fromisoformat(body["mentee"]["missed_reason"]["created_at"]) == at(90)
    assert body["mentor"]["missed_reason"] is None


# --------------------------------------------------------------------------
# The timeline
# --------------------------------------------------------------------------


async def moved_chain(engine: AsyncEngine) -> tuple[UUID, UUID, UUID, UUID]:
    """A request, accepted, moved by the mentee to a new time, joined by both,
    completed, and the mentor saying why they were late. Returns
    `(first, moved, mentor, mentee)`."""
    made, _ = await mentor(engine)
    first = await booked(engine, made, "cancelled", starts_in=dt.timedelta(days=-3))
    mentee = await mentee_of(engine, first)
    moved = await booked(
        engine,
        made,
        "completed",
        starts_in=dt.timedelta(days=-2, hours=5),
        moved_from=first,
        mentee=mentee,
    )
    await event(engine, first, None, "pending_mentor_approval", at(0), actor=mentee)
    await event(engine, first, "pending_mentor_approval", "confirmed", at(5), actor=made)
    await event(
        engine,
        first,
        "confirmed",
        "cancelled",
        at(10),
        actor=mentee,
        reason="rescheduled",
        note="Clash with an exam",
    )
    # The move's own creation, the same instant: drawn by the `moved` card.
    await event(engine, moved, None, "confirmed", at(10), actor=mentee)
    await participant(engine, moved, "mentor", joined=20, left=60)
    await participant(engine, moved, "mentee", joined=25, left=60)
    await event(engine, moved, "confirmed", "completed", at(70), kind="system")
    await missed(engine, moved, made, at(80))
    return first, moved, made, mentee


async def test_the_timeline_spans_the_move_chain_oldest_first(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    _, moved, made, mentee = await moved_chain(db_engine)
    # Another booking between the same two people is not this chain's.
    other = await booked(db_engine, made, "no_show", starts_in=dt.timedelta(days=-1), mentee=mentee)
    await event(db_engine, other, None, "confirmed", at(3), actor=mentee)
    await participant(db_engine, other, "mentor", joined=4, left=None)
    await missed(db_engine, other, mentee, at(6))
    token = await admin_token(db_engine)

    body = await drawer(api_client, token, moved)

    assert [(card["kind"], card["actor"]) for card in body["events"]] == [
        ("requested", "mentee"),
        ("accepted", "mentor"),
        ("moved", "mentee"),
        ("joined", "mentor"),
        ("joined", "mentee"),
        ("settled_completed", "system"),
        ("missed_reason_given", "mentor"),
    ]
    assert [dt.datetime.fromisoformat(card["at"]) for card in body["events"]] == [
        at(minutes) for minutes in (0, 5, 10, 20, 25, 70, 80)
    ]
    assert body["mentor"]["missed_reason"] is not None


async def test_a_move_to_meet_is_a_card_by_whoever_moved_it(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Decision 392: a Daily call nobody could get into, moved to Google Meet."""
    _, moved, _, mentee = await moved_chain(db_engine)
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE sessions SET moved_to_meet_at = :at, moved_to_meet_by = :by WHERE id = :s"
            ),
            {"at": at(22), "by": mentee, "s": moved},
        )
    token = await admin_token(db_engine)

    body = await drawer(api_client, token, moved)

    cards = [(card["kind"], card["actor"], card["at"]) for card in body["events"]]
    assert ("moved_to_meet", "mentee", at(22).isoformat().replace("+00:00", "Z")) in [
        (kind, actor, when.replace("+00:00", "Z")) for kind, actor, when in cards
    ]
    kinds = [card["kind"] for card in body["events"]]
    assert kinds.index("joined") < kinds.index("moved_to_meet") < kinds.index("settled_completed")


async def test_an_old_id_in_a_chain_reads_the_chains_latest_session(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """As the list's `q` does with a chain's id: the latest session's row,
    people and timeline, whichever id of the chain is asked for."""
    first, moved, _, mentee = await moved_chain(db_engine)
    async with db_engine.begin() as conn:
        offering = (
            await conn.execute(
                text("SELECT session_type_id FROM sessions WHERE id = :s"), {"s": moved}
            )
        ).scalar_one()
    question, _ = await add_question(db_engine, offering)
    await add_answer(
        db_engine, await add_submission(db_engine, moved, mentee), question, answer_text="Hi"
    )
    token = await admin_token(db_engine)

    earlier = await drawer(api_client, token, first)

    assert earlier == await drawer(api_client, token, moved)
    assert (earlier["id"], earlier["status"]) == (str(moved), "completed")
    assert [answer["text"] for answer in earlier["answers"]] == ["Hi"]


async def test_a_move_is_one_card_with_both_times(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    first, moved, _, _ = await moved_chain(db_engine)
    async with db_engine.begin() as conn:
        rows = await conn.execute(
            text("SELECT id, starts_at FROM sessions WHERE id IN (:a, :b)"),
            {"a": first, "b": moved},
        )
        starts: dict[UUID, dt.datetime] = {row.id: row.starts_at for row in rows}

    body = await drawer(api_client, await admin_token(db_engine), moved)

    (card,) = [card for card in body["events"] if card["kind"] == "moved"]
    assert card["reason_code"] == "rescheduled"
    assert card["reason_text"] == "Clash with an exam"
    assert dt.datetime.fromisoformat(card["from_starts_at"]) == starts[first]
    assert dt.datetime.fromisoformat(card["to_starts_at"]) == starts[moved]
    assert (card["previous_session_id"], card["next_session_id"]) == (str(first), str(moved))
    assert not any(c["kind"] in ("cancelled", "confirmed") for c in body["events"])


async def test_a_withdrawal_coded_rescheduled_is_a_move_too(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    made, _ = await mentor(db_engine)
    first = await booked(db_engine, made, "withdrawn")
    mentee = await mentee_of(db_engine, first)
    moved = await booked(
        db_engine, made, "pending_mentor_approval", moved_from=first, mentee=mentee
    )
    await event(db_engine, first, None, "pending_mentor_approval", at(0), actor=mentee)
    await event(
        db_engine,
        first,
        "pending_mentor_approval",
        "withdrawn",
        at(5),
        actor=mentee,
        reason="rescheduled",
    )
    await event(db_engine, moved, None, "pending_mentor_approval", at(5), actor=mentee)

    body = await drawer(api_client, await admin_token(db_engine), moved)

    assert [card["kind"] for card in body["events"]] == ["requested", "moved"]
    assert body["events"][1]["next_session_id"] == str(moved)


async def test_the_other_cards_carry_no_move(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    _, moved, _, _ = await moved_chain(db_engine)

    body = await drawer(api_client, await admin_token(db_engine), moved)

    for card in body["events"]:
        if card["kind"] != "moved":
            assert [
                card[key]
                for key in (
                    "from_starts_at",
                    "to_starts_at",
                    "previous_session_id",
                    "next_session_id",
                )
            ] == [None] * 4


async def test_a_missed_reason_card_carries_the_reason_and_the_note(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    _, moved, _, _ = await moved_chain(db_engine)

    body = await drawer(api_client, await admin_token(db_engine), moved)

    card = body["events"][-1]
    assert (card["kind"], card["reason_code"], card["reason_text"]) == (
        "missed_reason_given",
        "forgot",
        "Slept through it",
    )


@pytest.mark.parametrize(
    ("kind", "to_status", "card", "actor"),
    [
        ("admin", "cancelled", "cancelled", "admin"),
        ("system", "expired", "expired", "system"),
        ("api", "declined", "declined", "system"),
    ],
)
async def test_who_acted_is_named_as_the_list_names_a_canceller(
    api_client: httpx.AsyncClient,
    db_engine: AsyncEngine,
    kind: str,
    to_status: str,
    card: str,
    actor: str,
) -> None:
    made, _ = await mentor(db_engine)
    session_id = await booked(db_engine, made, to_status)
    await event(
        db_engine,
        session_id,
        "pending_mentor_approval",
        to_status,
        at(5),
        actor=made if kind == "admin" else None,
        kind=kind,
    )

    body = await drawer(api_client, await admin_token(db_engine), session_id)

    assert [(c["kind"], c["actor"]) for c in body["events"]] == [(card, actor)]


async def test_an_instant_booking_opens_with_confirmed(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    made, _ = await mentor(db_engine)
    session_id = await booked(db_engine, made, "confirmed")
    await event(
        db_engine,
        session_id,
        None,
        "confirmed",
        at(0),
        actor=await mentee_of(db_engine, session_id),
    )

    body = await drawer(api_client, await admin_token(db_engine), session_id)

    assert [(c["kind"], c["actor"]) for c in body["events"]] == [("confirmed", "mentee")]
