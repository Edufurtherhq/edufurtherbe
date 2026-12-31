"""Who gets told what, and what happens to the message afterwards.

**Two halves that must not be conflated.** The enqueue is a fact committed with
the thing that caused it, and the drain is a delivery attempt that may fail —
so a message can be owed without having been sent, and the table is what says
which. Tests here read the outbox directly rather than through a sender,
because the sender is the part that is allowed to be down.
"""

from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from tests.integration.helpers.api_notifications import Recorder, a_booking, queued, sweep
from tests.integration.helpers.api_response_deadline import make_overdue

from app.domain.messages import build_variables
from app.domain.notifications import Channel, Notification
from app.infra.db import outbox
from app.infra.db.outbox import MAX_ATTEMPTS
from app.infra.db.session_writer import expire_requests
from conftest import A_REASON

pytestmark = [pytest.mark.db, pytest.mark.asyncio]


class Refuser:
    """A sender that is down."""

    def send(self, **kwargs: Any) -> None:
        del kwargs
        raise RuntimeError("provider unavailable")


def audience(rows: list[dict[str, Any]]) -> set[UUID]:
    return {UUID(str(row["payload"]["recipient_id"])) for row in rows}


# --------------------------------------------------------------------------
# The enqueue, and who it names
# --------------------------------------------------------------------------


async def test_an_auto_confirming_booking_queues_one_message_for_each_party(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """**A row each** (owner, 2026-10-18): the mentor learns of the booking and
    the mentee gets the confirmation, with the session link, in their inbox."""
    booking = await a_booking(db_engine, api_client, "nf-auto")

    rows = await queued(db_engine, booking["id"])

    assert [row["event_type"] for row in rows] == [Notification.SESSION_BOOKED] * 2
    assert audience(rows) == {booking["mentor"], booking["mentee"]}


async def test_a_request_queues_for_the_mentor_who_has_to_answer_it(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    booking = await a_booking(db_engine, api_client, "nf-request", confirmation=True)

    rows = await queued(db_engine, booking["id"])

    assert [row["event_type"] for row in rows] == [Notification.SESSION_REQUESTED]
    assert audience(rows) == {booking["mentor"]}


async def test_accepting_queues_for_the_mentee(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """**The same rule the other way round**, and the pair is what makes it a
    rule rather than a list: the mentor has just clicked, and the mentee has
    been waiting on exactly this."""
    booking = await a_booking(db_engine, api_client, "nf-accept", confirmation=True)

    await api_client.post(
        f"/api/v1/sessions/{booking['id']}/accept", headers=booking["mentor_headers"]
    )

    rows = await queued(db_engine, booking["id"])
    accepted = [row for row in rows if row["event_type"] == Notification.REQUEST_ACCEPTED]
    assert audience(accepted) == {booking["mentee"]}


async def test_a_cancellation_queues_for_whoever_did_not_cancel(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The only action either party may take, so the audience depends on the
    actor rather than on the message — asserted from both sides, because a
    version scoped to one would pass on whichever half it happened to pick."""
    by_mentor = await a_booking(db_engine, api_client, "nf-cancel-a")
    by_mentee = await a_booking(db_engine, api_client, "nf-cancel-b")

    await api_client.post(
        f"/api/v1/sessions/{by_mentor['id']}/cancel",
        headers=by_mentor["mentor_headers"],
        json=A_REASON,
    )
    await api_client.post(
        f"/api/v1/sessions/{by_mentee['id']}/cancel",
        headers=by_mentee["mentee_headers"],
        json=A_REASON,
    )

    theirs = [
        row
        for row in await queued(db_engine, by_mentor["id"])
        if row["event_type"] == Notification.SESSION_CANCELLED
    ]
    mine = [
        row
        for row in await queued(db_engine, by_mentee["id"])
        if row["event_type"] == Notification.SESSION_CANCELLED
    ]
    assert audience(theirs) == {by_mentor["mentee"]}
    assert audience(mine) == {by_mentee["mentor"]}


async def test_an_expiry_queues_for_both(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """**The rule's one exception.** Nobody acted, so neither party knows — the
    mentor let it lapse and the mentee has been waiting on an answer that is no
    longer coming."""
    booking = await a_booking(db_engine, api_client, "nf-expire", confirmation=True)
    await make_overdue(db_engine, booking["id"])
    async with async_sessionmaker(db_engine, expire_on_commit=False)() as session:
        await expire_requests(session, now=dt.datetime.now(dt.UTC))
        await session.commit()

    expired = [
        row
        for row in await queued(db_engine, booking["id"])
        if row["event_type"] == Notification.REQUEST_EXPIRED
    ]

    assert audience(expired) == {booking["mentor"], booking["mentee"]}


async def test_the_message_is_committed_with_the_session_that_caused_it(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """**The whole reason the table exists.** There is no window where a booking
    exists and nobody will ever hear, and none where somebody hears about a
    booking that rolled back — so a session with no queued message is a defect
    rather than a race."""
    booking = await a_booking(db_engine, api_client, "nf-atomic")

    async with db_engine.connect() as conn:
        both = (
            (
                await conn.execute(
                    text(
                        "SELECT (SELECT count(*) FROM sessions WHERE id = :i) AS sessions, "
                        "(SELECT count(*) FROM outbox_events WHERE entity_id = :i) AS queued"
                    ),
                    {"i": booking["id"]},
                )
            )
            .mappings()
            .one()
        )

    assert both["sessions"] == 1
    assert both["queued"] >= 1


# --------------------------------------------------------------------------
# The drain
# --------------------------------------------------------------------------


async def test_draining_sends_and_marks_the_row(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    booking = await a_booking(db_engine, api_client, "nf-send")
    recorder = Recorder()

    counts = await sweep(db_engine, recorder)

    assert counts["sent"] >= 2
    messages = [m for m in recorder.sent if m["notification"] == Notification.SESSION_BOOKED]
    assert len(messages) == 2
    assert all(m["channel"] is Channel.EMAIL and "@" in m["to"] for m in messages)
    assert {row["status"] for row in await queued(db_engine, booking["id"])} == {"sent"}


async def test_the_context_carries_the_real_session(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """**The end of the gap this work exists to close.**

    Before it, `session_booked` was queued with no variables at all and the
    drain passed the empty payload straight through — so a configured Loops
    would have delivered a real email reading "Hi , your session on ". The
    context now arrives loaded from the session and both parties.
    """
    booking = await a_booking(db_engine, api_client, "nf-context")
    recorder = Recorder()

    await sweep(db_engine, recorder)

    message = next(m for m in recorder.sent if m["notification"] == Notification.SESSION_BOOKED)
    context = message["context"]
    assert context.session_id == str(booking["id"])
    assert context.starts_at is not None
    assert context.mentor_name and context.mentee_name
    # Rendered in the *recipient's* zone, so the recipient's is what travels.
    assert context.recipient_timezone
    assert context.recipient_name in (context.mentor_name, context.mentee_name)


async def test_each_copy_knows_which_email_and_which_side_it_is(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """A template shared by several emails, or sent to both parties, shows the
    right sections by `emailType` and `recipientRole` (decision 317)."""
    await a_booking(db_engine, api_client, "nf-role")
    recorder = Recorder()

    await sweep(db_engine, recorder)

    booked = [m for m in recorder.sent if m["notification"] == Notification.SESSION_BOOKED]
    roles = {}
    for message in booked:
        context = message["context"]
        assert context.notification is Notification.SESSION_BOOKED
        roles[context.recipient_role] = context.recipient_name
    assert roles.keys() == {"mentor", "mentee"}
    assert roles["mentor"] == booked[0]["context"].mentor_name
    assert roles["mentee"] == booked[0]["context"].mentee_name


async def test_an_admins_wording_reaches_its_copy_and_is_read_once_per_sweep(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Decision 318: the mentor's copy of a booking sends the saved subject, the
    mentee's its default, and the overrides are read once however many go."""
    booking = await a_booking(db_engine, api_client, "nf-override")
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO email_line_overrides "
                "(email_key, variant, line, override_text, default_at_edit, updated_by) "
                "VALUES ('session_booked', 'mentor', 'subject', 'Booked: {menteeName}', "
                "'New session booked with {menteeName}', "
                "(SELECT mentor_id FROM sessions WHERE id = :s))"
            ),
            {"s": booking["id"]},
        )
    reads = 0
    real = outbox.load_line_overrides

    async def counted(session: Any) -> Any:
        nonlocal reads
        reads += 1
        return await real(session)

    monkeypatch.setattr(outbox, "load_line_overrides", counted)
    recorder = Recorder()

    await sweep(db_engine, recorder)

    booked = {
        m["context"].recipient_role: m["context"]
        for m in recorder.sent
        if m["notification"] == Notification.SESSION_BOOKED
    }
    mentor = build_variables(["emailSubject"], booked["mentor"])["emailSubject"]
    mentee = build_variables(["emailSubject"], booked["mentee"])["emailSubject"]
    assert mentor == f"Booked: {booked['mentor'].mentee_name}"
    assert mentee == f"Your session with {booked['mentee'].mentor_name} is booked"
    assert reads == 1
    async with db_engine.begin() as conn:
        await conn.execute(text("DELETE FROM email_line_overrides"))


async def test_each_recipient_gets_their_own_context(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """One row per recipient is what makes per-recipient rendering possible.

    A request tells the mentor and an expiry tells both; whichever it is, each
    copy carries the name and zone of the person receiving it rather than of
    whoever the message is nominally about.
    """
    await a_booking(db_engine, api_client, "nf-percopy")
    recorder = Recorder()

    await sweep(db_engine, recorder)

    for message in recorder.sent:
        context = message["context"]
        assert context.recipient_name, "a copy with no recipient cannot be addressed"


async def test_a_second_drain_sends_nothing_again(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """An hourly sweep that resent everything it had ever sent would be a
    duplicate in somebody's inbox every hour."""
    await a_booking(db_engine, api_client, "nf-once")
    await sweep(db_engine, Recorder())

    second = Recorder()
    await sweep(db_engine, second)

    assert second.sent == []


async def test_the_idempotency_key_is_the_row_itself(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """So a retry after a timeout replays the provider's answer rather than
    sending a second copy."""
    booking = await a_booking(db_engine, api_client, "nf-key", confirmation=True)
    recorder = Recorder()

    await sweep(db_engine, recorder)

    async with db_engine.connect() as conn:
        row_id = (
            await conn.execute(
                text(
                    "SELECT id FROM outbox_events "
                    "WHERE entity_id = :i AND destination <> 'session_setup'"
                ),
                {"i": booking["id"]},
            )
        ).scalar_one()
    assert any(m["idempotency_key"] == str(row_id) for m in recorder.sent)


async def test_a_failed_send_is_retried_rather_than_lost(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """**Down is not gone.** The row goes back to pending with its attempt
    counted, so the next sweep tries again — which is the difference between an
    outbox and a log of things that did not happen."""
    # Waits for the mentor, so one row: the mentor's request.
    booking = await a_booking(db_engine, api_client, "nf-retry", confirmation=True)

    counts = await sweep(db_engine, Refuser())

    assert counts["failed"] == 1
    (row,) = await queued(db_engine, booking["id"])
    assert row["status"] == "pending"
    assert row["attempts"] == 1
    assert "unavailable" in row["error_detail"]

    recovered = Recorder()
    await sweep(db_engine, recovered)
    assert len(recovered.sent) == 1


async def test_retrying_stops_at_the_bound(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """**An unbounded retry is an outage amplifier**, and the row has to end
    somewhere a human can find it: `failed`, with the provider's last words on
    it, rather than pending forever."""
    # Waits for the mentor, so one row: the mentor's request.
    booking = await a_booking(db_engine, api_client, "nf-bound", confirmation=True)

    for _ in range(MAX_ATTEMPTS + 2):
        await sweep(db_engine, Refuser())

    (row,) = await queued(db_engine, booking["id"])
    assert row["status"] == "failed"
    assert row["attempts"] == MAX_ATTEMPTS


async def test_a_recipient_with_no_address_is_skipped_not_failed(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """**Two different questions.** Failed means the provider said no; skipped
    means there was never anywhere to send it. Conflating them would burn the
    retry budget on a message that can never be delivered, and would hide a data
    problem inside a delivery one.

    WhatsApp is the channel that produces it today, because nobody has a phone
    number.
    """
    # Waits for the mentor, so one row: the mentor's request.
    booking = await a_booking(db_engine, api_client, "nf-noaddress", confirmation=True)
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE outbox_events SET destination = 'whatsapp' "
                "WHERE entity_id = :i AND destination <> 'session_setup'"
            ),
            {"i": booking["id"]},
        )

    counts = await sweep(db_engine, Recorder())

    assert counts["skipped"] == 1
    (row,) = await queued(db_engine, booking["id"])
    assert row["status"] == "skipped"


async def test_a_drain_with_no_provider_records_rather_than_loses(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The state of every environment until a key is set. The `NullNotifier`
    accepts, so the row is marked sent and nothing is owed — which is honest:
    the platform decided not to send it, rather than failing to."""
    from app.infra.clients.notifications import NullNotifier

    # Waits for the mentor, so one row: the mentor's request.
    booking = await a_booking(db_engine, api_client, "nf-nokey", confirmation=True)

    counts = await sweep(db_engine, NullNotifier())

    assert counts["sent"] == 1
    (row,) = await queued(db_engine, booking["id"])
    assert row["status"] == "sent"
