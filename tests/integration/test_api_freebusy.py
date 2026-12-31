"""A mentor's own calendar, subtracted from what a mentee may book.

**The two halves of `busy` are indistinguishable by the time they are
subtracted**, and that is the design: a commitment is a commitment whether this
platform booked it or Google merely knows about it. So the assertions here are
about the *seam* — that the read happens at all, that it happens once, that it
happens again just before a booking is written, and that failing it costs nothing.

**Failing open is asserted as hard as failing correctly.** ADR 0004 calls
free/busy advisory and says it "must never be treated as the mechanism that
prevents double booking" — so an outage must degrade to declared availability,
not empty every connected mentor's calendar. A test that only proved the
subtraction works would let the opposite ship.
"""

from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from tests.integration.factories import token_for
from tests.integration.helpers.api_booking import a_mentee, body, key
from tests.integration.helpers.api_freebusy import (
    DAY,
    KEY,
    FakeGoogle,
    a_mentee_for,
    book_at,
    configured,
    connect_calendar,
    read_slots,
)
from tests.integration.helpers.api_response_deadline import a_request
from tests.integration.helpers.api_session_move import a_booking, move
from tests.integration.helpers.api_session_suggestions import another_slot, end_with_suggestion
from tests.integration.helpers.api_slots import at, make_mentor
from tests.off_the_loop import guarded

from app.domain.availability import UtcInterval
from app.infra.clients.meetings import CalendarAccessRevokedError, VenueUnavailableError
from app.infra.db.slot_store import offered_slot, read_ahead
from conftest import PLATFORM_WINDOW, bearer

pytestmark = [pytest.mark.db, pytest.mark.asyncio]


def wire(client: httpx.AsyncClient, google: FakeGoogle | None) -> None:
    """Put settings and a mentor free/busy reader on `app.state`, as main.py would."""
    from app.infra.db.calendar_store import MentorFreeBusy, NullFreeBusy

    app = client._transport.app  # type: ignore[attr-defined]
    app.state.settings = configured()
    app.state.free_busy = (
        NullFreeBusy()
        if google is None
        else MentorFreeBusy(
            client_id="cid",
            client_secret="gcs",  # noqa: S106
            key=KEY,
            reader=guarded("free/busy reader", google),
        )
    )


async def connection_row(engine: AsyncEngine, mentor: UUID) -> dict[str, Any]:
    async with engine.begin() as conn:
        return dict(
            (
                await conn.execute(
                    text(
                        "SELECT status, last_error, refresh_token_encrypted "
                        "FROM calendar_connections WHERE user_id = :u"
                    ),
                    {"u": mentor},
                )
            )
            .mappings()
            .one()
        )


# --------------------------------------------------------------------------
# The subtraction
# --------------------------------------------------------------------------


async def test_a_mentors_own_commitment_is_not_offered(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """09:00-12:00 Lagos at 45 minutes offers 08:00Z, 08:45Z, 09:30Z, 10:15Z.

    Google says the mentor is busy 08:45-09:30Z. That slot goes; the rest stay
    where they were, because **the grid is not re-anchored** — the same rule a
    booked session follows, and the reason a 45-minute window never starts
    offering 09:15.
    """
    mentor, session_type = await make_mentor(db_engine, "fb-subtract")
    await connect_calendar(db_engine, mentor)
    google = FakeGoogle(busy=(UtcInterval(at(DAY, "08:45"), at(DAY, "09:30")),))
    wire(api_client, google)

    starts = await read_slots(api_client, mentor, session_type)

    assert at(DAY, "08:45") not in starts
    assert at(DAY, "08:00") in starts
    assert at(DAY, "10:15") in starts


async def test_a_commitment_ending_when_a_slot_starts_does_not_block_it(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """`UtcInterval` is half-open, and Google's periods inherit that.

    A meeting ending at 09:30 and a slot starting at 09:30 are adjacent, not
    overlapping — the same `[)` that lets 09:00-12:00 and 12:00-14:00 touch in
    the exclusion constraint. Worth its own test because the intuitive reading
    is that the slot is consumed, and quietly dropping it would cost every
    connected mentor a bookable hour after each meeting.
    """
    mentor, session_type = await make_mentor(db_engine, "fb-adjacent")
    await connect_calendar(db_engine, mentor)
    wire(api_client, FakeGoogle(busy=(UtcInterval(at(DAY, "08:45"), at(DAY, "09:30")),)))

    starts = await read_slots(api_client, mentor, session_type)

    assert at(DAY, "09:30") in starts


async def test_an_unconnected_mentor_costs_no_google_call(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Most mentors have connected nothing, and must stay byte-identical."""
    mentor, session_type = await make_mentor(db_engine, "fb-unconnected")
    google = FakeGoogle(busy=(UtcInterval(at(DAY, "08:45"), at(DAY, "09:30")),))
    wire(api_client, google)

    starts = await read_slots(api_client, mentor, session_type)

    assert google.calls == []
    assert at(DAY, "08:45") in starts


async def test_one_request_covers_the_whole_span(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Not one per day. This endpoint takes no token."""
    mentor, session_type = await make_mentor(db_engine, "fb-one-call")
    await connect_calendar(db_engine, mentor)
    google = FakeGoogle()
    wire(api_client, google)

    await api_client.get(
        f"/api/v1/users/{mentor}/availability/slots"
        f"?session_type_id={session_type}&start={DAY}&end={DAY + dt.timedelta(days=56)}"
    )

    assert len(google.calls) == 1
    span = google.calls[0]
    assert (span["end"] - span["start"]).days >= 56


# --------------------------------------------------------------------------
# Failing open
# --------------------------------------------------------------------------


async def test_google_being_unreachable_leaves_the_slots_alone(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """An outage degrades to declared availability. It does not empty a calendar."""
    mentor, session_type = await make_mentor(db_engine, "fb-outage")
    await connect_calendar(db_engine, mentor)
    wire(api_client, FakeGoogle(raises=VenueUnavailableError("google is down")))

    starts = await read_slots(api_client, mentor, session_type)

    assert at(DAY, "08:00") in starts
    assert at(DAY, "08:45") in starts


async def test_a_transient_failure_does_not_cost_the_mentor_their_connection(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """A rate limit must not become a re-consent."""
    mentor, session_type = await make_mentor(db_engine, "fb-transient")
    await connect_calendar(db_engine, mentor)
    wire(api_client, FakeGoogle(raises=VenueUnavailableError("429 rate limited")))

    await read_slots(api_client, mentor, session_type)

    row = await connection_row(db_engine, mentor)
    assert row["status"] == "active"
    assert row["last_error"] is None


# --------------------------------------------------------------------------
# A dead grant
# --------------------------------------------------------------------------


@pytest.mark.isolated_db
async def test_a_revoked_grant_is_recorded_and_stops_being_called(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """ADR 0004 names the absence of exactly this as a live gap.

    The write is on a read path, which is unusual and is safe because it is
    self-limiting: once the status leaves `active` the mentor is invisible to
    the token lookup, so the second request makes no call and no second write.
    """
    mentor, session_type = await make_mentor(db_engine, "fb-revoked")
    await connect_calendar(db_engine, mentor)
    google = FakeGoogle(raises=CalendarAccessRevokedError("the grant was revoked"))
    wire(api_client, google)

    first = await read_slots(api_client, mentor, session_type)
    second = await read_slots(api_client, mentor, session_type)

    assert at(DAY, "08:00") in first
    assert at(DAY, "08:00") in second
    assert len(google.calls) == 1
    row = await connection_row(db_engine, mentor)
    assert row["status"] == "error"
    assert "revoked" in row["last_error"]
    # A grant Google has rejected is no longer a credential.
    assert row["refresh_token_encrypted"] == ""


@pytest.mark.isolated_db
async def test_the_mentor_can_see_why_it_stopped(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """**The gap this test used to record, now closed.**

    It asserted `null` — the row survived with its `last_error` so support could
    see it, but the mentor was shown nothing to distinguish "you never
    connected" from "your grant was revoked and we stopped reading". That was
    deferred to the connection-health work ADR 0004 asks for, and this is it.

    `revoked` is still hidden: a mentor who disconnected on purpose already
    knows, and showing it back would read as a disconnect that did not take.
    """
    mentor, session_type = await make_mentor(db_engine, "fb-visible")
    await connect_calendar(db_engine, mentor)
    wire(api_client, FakeGoogle(raises=CalendarAccessRevokedError("the grant was revoked")))
    token = await token_for(db_engine, mentor)

    await read_slots(api_client, mentor, session_type)
    response = await api_client.get("/api/v1/me/calendar", headers=bearer(token))

    assert response.status_code == 200
    body = response.json()
    assert body is not None, "a broken connection must not read as never connected"
    assert body["status"] == "error"
    assert "revoked" in body["last_error"]
    assert "a-refresh-token" not in response.text, "no read model may carry a credential"


# --------------------------------------------------------------------------
# The booking write, which is the one that matters
# --------------------------------------------------------------------------


async def test_booking_over_a_google_conflict_is_refused(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """**Read again for the booking, not only at slot render.**

    Free/busy is eventually consistent, so a grid built seconds ago can miss a
    conflict written since. This is the last look before the write, and it comes
    free because booking already asks `list_slots` for legality rather than
    re-deriving it.
    """
    mentor, session_type = await make_mentor(db_engine, "fb-book-no", notice=0)
    await connect_calendar(db_engine, mentor)
    mentee_auth = await a_mentee_for(db_engine, "fb-book-no")
    wire(api_client, FakeGoogle(busy=(UtcInterval(at(DAY, "08:45"), at(DAY, "09:30")),)))

    response = await book_at(api_client, session_type, mentee_auth, at(DAY, "08:45"))

    assert response.status_code == 422
    assert "not available" in response.text


async def test_booking_a_free_instant_still_works(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    mentor, session_type = await make_mentor(db_engine, "fb-book-yes", notice=0)
    await connect_calendar(db_engine, mentor)
    mentee_auth = await a_mentee_for(db_engine, "fb-book-yes")
    wire(api_client, FakeGoogle(busy=(UtcInterval(at(DAY, "08:45"), at(DAY, "09:30")),)))

    response = await book_at(api_client, session_type, mentee_auth, at(DAY, "08:00"))

    assert response.status_code == 201, response.text


async def test_the_early_read_covers_what_the_booking_check_asks(db_engine: AsyncEngine) -> None:
    """Narrower, and a commitment outside it would be booked over unseen."""
    mentor, session_type = await make_mentor(db_engine, "fb-span", notice=0)
    asked: list[tuple[dt.datetime, dt.datetime]] = []

    class Noting:
        async def busy(
            self, _s: AsyncSession, _u: UUID, start: dt.datetime, end: dt.datetime
        ) -> tuple[UtcInterval, ...]:
            asked.append((start, end))
            return ()

    async with AsyncSession(db_engine) as session:
        await read_ahead(session, Noting(), mentor, at(DAY, "08:45"))
        await offered_slot(
            session,
            mentor,
            session_type,
            at(DAY, "08:45"),
            now=dt.datetime.now(dt.UTC),
            window=PLATFORM_WINDOW,
            external_busy=Noting(),
        )

    assert len(asked) == 2
    assert asked[0] == asked[1]


def an_hour_from(starts_at: str) -> FakeGoogle:
    """A calendar with something in it at this time, and nothing else."""
    start = dt.datetime.fromisoformat(starts_at)
    return FakeGoogle(busy=(UtcInterval(start, start + dt.timedelta(hours=1)),))


async def test_moving_over_a_google_conflict_is_refused_and_moves_nothing(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    booking = await a_booking(api_client, db_engine, "fb-move")
    await connect_calendar(db_engine, booking["mentor"])
    wire(api_client, an_hour_from(booking["starts"][2]))

    refused = await move(api_client, booking, booking["starts"][2])

    assert refused.status_code == 422, refused.text
    kept = await api_client.get(f"/api/v1/sessions/{booking['id']}", headers=booking["headers"])
    assert kept.json()["status"] == "confirmed"


async def test_nobody_elses_request_reaches_a_mentors_calendar(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Asked before the booking or move is judged, so it is scoped itself: how
    long the refusal took would say whose calendar is connected."""
    booking = await a_booking(api_client, db_engine, "fb-stranger")
    await connect_calendar(db_engine, booking["mentor"])
    _, stranger = await a_mentee(db_engine, "fb-stranger-other")
    google = FakeGoogle()
    wire(api_client, google)

    moved = await move(api_client, booking, booking["starts"][2], headers=stranger)
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE session_types SET is_active = false WHERE id = :i"),
            {"i": booking["session_type"]},
        )
    booked = await api_client.post(
        "/api/v1/sessions",
        json=body(booking["session_type"], booking["starts"][1]),
        headers=stranger | key(),
    )

    assert (moved.status_code, booked.status_code) == (404, 404)
    assert google.calls == []


async def test_offering_a_time_over_a_google_conflict_is_refused(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    request = await a_request(db_engine, api_client, "fb-offer")
    at_ = await another_slot(api_client, request)
    await connect_calendar(db_engine, request["mentor_id"])
    wire(api_client, an_hour_from(at_))

    refused = await end_with_suggestion(api_client, request, "decline", at_)

    assert refused.status_code == 422, refused.text
    kept = await api_client.get(f"/api/v1/sessions/{request['id']}", headers=request["mentee"])
    assert kept.json()["status"] == "pending_mentor_approval"


async def test_an_outage_does_not_stop_a_booking(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The whole point of failing open, stated where it is riskiest.

    Refusing here would make a third party's bad afternoon an outage for this
    platform, and would promote an advisory check to an authoritative one.
    """
    mentor, session_type = await make_mentor(db_engine, "fb-book-outage", notice=0)
    await connect_calendar(db_engine, mentor)
    mentee_auth = await a_mentee_for(db_engine, "fb-book-outage")
    wire(api_client, FakeGoogle(raises=VenueUnavailableError("google is down")))

    response = await book_at(api_client, session_type, mentee_auth, at(DAY, "08:45"))

    assert response.status_code == 201, response.text
