"""The embedded call page's endpoints (decision 393): a token for daily-js that
records nothing, and the page's report of what happened, counted as entry
trouble by its problem."""

from __future__ import annotations

import datetime as dt
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.helpers.api_meeting_provisioning import (
    a_mentor_on,
    move_start,
    pressed_in_time,
    started,
)
from tests.integration.helpers.entry_trouble import by_role, join_url, presses, trouble
from tests.integration.helpers.presence_in_room import a_daily_call, joined, send
from tests.integration.meeting_fakes import FakeDoor

from app.infra.clients.meetings import VenueUnavailableError

pytestmark = [pytest.mark.db, pytest.mark.asyncio]


def token_url(session: dict[str, Any]) -> str:
    return f"/api/v1/sessions/{session['id']}/call-token"


def report_url(session: dict[str, Any]) -> str:
    return f"/api/v1/sessions/{session['id']}/call-report"


async def report(
    client: httpx.AsyncClient, session: dict[str, Any], headers: dict[str, str], **body: str
) -> httpx.Response:
    sent = await client.post(report_url(session), headers=headers, json=body)
    assert sent.status_code == 204, sent.text
    return sent


async def reported(engine: AsyncEngine, session_id: str) -> dict[str, str | None]:
    rows = await by_role(engine, session_id, "call_trouble_type")
    return {role: row.call_trouble_type for role, row in rows.items()}


async def test_a_party_gets_the_room_and_a_token_and_nothing_is_recorded(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, door: FakeDoor
) -> None:
    setup, session, _ = await a_daily_call(api_client, db_engine, "call-token")

    issued = await api_client.post(token_url(session), headers=setup["mentee_headers"])

    assert issued.status_code == 200, issued.text
    body = issued.json()
    assert (body["room_url"], body["meeting_token"]) == ("https://ef.daily.co/room", "minted-token")
    assert dt.datetime.fromisoformat(body["expires_at"]) == door.tokens[0]["closes_at"]
    assert door.tokens[0]["is_owner"] is False
    assert issued.headers["cache-control"] == "private, no-store"
    assert (await presses(db_engine, session["id"]))["mentee"] == (0, False)
    shown = await api_client.get(
        f"/api/v1/sessions/{session['id']}", headers=setup["mentee_headers"]
    )
    assert shown.json()["mentee"]["joined_at"] is None


async def test_the_mentor_s_token_hosts(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, door: FakeDoor
) -> None:
    setup, session, _ = await a_daily_call(api_client, db_engine, "call-token-host")

    await api_client.post(token_url(session), headers=setup["mentor_headers"])

    assert door.tokens[0]["is_owner"] is True


async def test_a_stranger_gets_no_token(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, door: FakeDoor
) -> None:
    _, session, _ = await a_daily_call(api_client, db_engine, "call-token-owner")
    other = await a_mentor_on(db_engine, "call-token-stranger", "daily")

    refused = await api_client.post(token_url(session), headers=other["mentee_headers"])

    assert refused.status_code == 404, refused.text
    assert door.tokens == []


async def test_before_the_room_opens_it_is_room_not_open(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, door: FakeDoor
) -> None:
    setup = await a_mentor_on(db_engine, "call-token-early", "daily")
    session = await started(db_engine, api_client, setup, minutes_ago=-30)

    refused = await api_client.post(token_url(session), headers=setup["mentee_headers"])

    assert refused.status_code == 409, refused.text
    assert refused.json()["type"] == "/problems/room-not-open"
    assert door.tokens == []


@pytest.mark.usefixtures("door")
async def test_a_late_first_timer_is_join_window_closed_and_an_early_one_gets_in(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    setup = await a_mentor_on(db_engine, "call-token-late", "daily")
    session = await started(db_engine, api_client, setup, minutes_ago=20)

    refused = await api_client.post(token_url(session), headers=setup["mentee_headers"])

    assert refused.status_code == 409, refused.text
    assert refused.json()["type"] == "/problems/join-window-closed"

    await pressed_in_time(db_engine, session["id"])
    back = await api_client.post(token_url(session), headers=setup["mentee_headers"])

    assert back.status_code == 200, back.text


async def test_a_meet_session_is_not_daily(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, door: FakeDoor
) -> None:
    setup = await a_mentor_on(db_engine, "call-token-meet", "google_meet")
    session = await started(db_engine, api_client, setup, minutes_ago=2)

    refused = await api_client.post(token_url(session), headers=setup["mentee_headers"])

    assert refused.status_code == 409, refused.text
    assert refused.json()["type"] == "/problems/not-daily"
    assert door.tokens == []


async def test_daily_refusing_is_a_bad_gateway(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, door: FakeDoor
) -> None:
    setup, session, _ = await a_daily_call(api_client, db_engine, "call-token-down")

    def refuse(**_: Any) -> str:
        raise VenueUnavailableError("Daily is down")

    door.token_for = refuse  # type: ignore[method-assign]

    failed = await api_client.post(token_url(session), headers=setup["mentee_headers"])

    assert failed.status_code == 502, failed.text


@pytest.mark.usefixtures("door")
async def test_a_join_error_is_trouble_at_once_for_that_party_only(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    setup, session, _ = await a_daily_call(api_client, db_engine, "report-join-error")

    await report(
        api_client, session, setup["mentee_headers"], outcome="join_error", type="join_error"
    )

    assert await trouble(api_client, setup, session["id"]) == (False, True)
    assert await reported(db_engine, session["id"]) == {"mentor": None, "mentee": "join_error"}


@pytest.mark.usefixtures("door")
@pytest.mark.parametrize("problem", ["load_failed", "browser_unsupported"])
async def test_the_other_failures_that_count(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, problem: str
) -> None:
    setup, session, _ = await a_daily_call(api_client, db_engine, f"report-{problem}")
    outcome = "load_failed" if problem == "load_failed" else "join_error"

    await report(api_client, session, setup["mentee_headers"], outcome=outcome, type=problem)

    assert await trouble(api_client, setup, session["id"]) == (False, True)


@pytest.mark.usefixtures("door")
async def test_a_failure_with_no_type_counts_as_its_outcome(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    setup, session, _ = await a_daily_call(api_client, db_engine, "report-untyped")

    await report(api_client, session, setup["mentee_headers"], outcome="load_failed")

    assert await reported(db_engine, session["id"]) == {"mentor": None, "mentee": "load_failed"}


@pytest.mark.usefixtures("door")
@pytest.mark.parametrize("problem", ["cam_blocked_os", "cam_in_use", "cam_not_found", "closed"])
async def test_problems_that_follow_the_person_are_recorded_only(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, problem: str
) -> None:
    setup, session, _ = await a_daily_call(api_client, db_engine, f"report-{problem}")

    await report(api_client, session, setup["mentee_headers"], outcome="join_error", type=problem)

    assert await trouble(api_client, setup, session["id"]) == (False, False)
    assert await reported(db_engine, session["id"]) == {"mentor": None, "mentee": None}


@pytest.mark.usefixtures("door")
async def test_a_blocked_camera_for_this_site_counts_even_in_the_room(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """Daily lets them in with no camera; Meet would ask again from scratch."""
    setup, session, venue = await a_daily_call(api_client, db_engine, "report-cam-site")
    mentee = str(venue["mentee_id"])
    at = dt.datetime.now(dt.UTC)
    await send(api_client, joined(venue["room"], mentee, at - dt.timedelta(seconds=5), "tab-1"))

    await report(
        api_client, session, setup["mentee_headers"], outcome="join_error", type="cam_blocked_site"
    )
    await report(api_client, session, setup["mentee_headers"], outcome="joined")
    await send(api_client, joined(venue["room"], mentee, at + dt.timedelta(seconds=5), "tab-2"))

    assert await trouble(api_client, setup, session["id"]) == (False, True)


@pytest.mark.usefixtures("door")
async def test_a_later_join_clears_a_reported_failure(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    setup, session, _ = await a_daily_call(api_client, db_engine, "report-cleared")
    await report(
        api_client, session, setup["mentee_headers"], outcome="join_error", type="join_error"
    )

    await report(api_client, session, setup["mentee_headers"], outcome="joined")

    assert await reported(db_engine, session["id"]) == {"mentor": None, "mentee": None}
    assert await trouble(api_client, setup, session["id"]) == (False, False)


@pytest.mark.usefixtures("door")
async def test_a_joined_report_answers_the_presses_daily_has_not(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """The page saw them get in, so their unanswered presses are answered, as a
    Daily sighting would; a later failure raises trouble again."""
    setup, session, _ = await a_daily_call(api_client, db_engine, "report-presses")
    for _ in range(2):
        pressed = await api_client.post(join_url(session), headers=setup["mentor_headers"])
        assert pressed.status_code == 200, pressed.text
    await report(
        api_client, session, setup["mentor_headers"], outcome="load_failed", type="load_failed"
    )
    assert await trouble(api_client, setup, session["id"]) == (True, False)

    await report(api_client, session, setup["mentor_headers"], outcome="joined")

    assert (await presses(db_engine, session["id"]))["mentor"] == (0, False)
    assert await reported(db_engine, session["id"]) == {"mentor": None, "mentee": None}
    assert await trouble(api_client, setup, session["id"]) == (False, False)

    await report(
        api_client, session, setup["mentor_headers"], outcome="join_error", type="join_error"
    )

    assert await trouble(api_client, setup, session["id"]) == (True, False)


@pytest.mark.usefixtures("door")
async def test_a_joined_report_keeps_a_blocked_camera(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    setup, session, _ = await a_daily_call(api_client, db_engine, "report-camera-joined")
    await report(
        api_client,
        session,
        setup["mentee_headers"],
        outcome="join_error",
        type="cam_blocked_site",
    )

    await report(api_client, session, setup["mentee_headers"], outcome="joined")

    assert (await reported(db_engine, session["id"]))["mentee"] == "cam_blocked_site"


@pytest.mark.usefixtures("door")
async def test_daily_seeing_them_after_the_report_clears_it_and_before_does_not(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    setup, session, venue = await a_daily_call(api_client, db_engine, "report-seen")
    mentee = str(venue["mentee_id"])
    at = dt.datetime.now(dt.UTC)
    await report(
        api_client, session, setup["mentee_headers"], outcome="load_failed", type="load_failed"
    )

    await send(api_client, joined(venue["room"], mentee, at - dt.timedelta(minutes=1), "old"))

    assert (await reported(db_engine, session["id"]))["mentee"] == "load_failed"

    await send(api_client, joined(venue["room"], mentee, at + dt.timedelta(seconds=30), "new"))

    assert (await reported(db_engine, session["id"]))["mentee"] is None


@pytest.mark.usefixtures("door")
async def test_left_changes_nothing(api_client: httpx.AsyncClient, db_engine: AsyncEngine) -> None:
    setup, session, _ = await a_daily_call(api_client, db_engine, "report-left")
    await report(
        api_client, session, setup["mentee_headers"], outcome="join_error", type="join_error"
    )

    await report(api_client, session, setup["mentee_headers"], outcome="left")

    assert (await reported(db_engine, session["id"]))["mentee"] == "join_error"


async def test_a_meet_session_keeps_no_report(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    setup = await a_mentor_on(db_engine, "report-meet", "google_meet")
    session = await started(db_engine, api_client, setup, minutes_ago=2)

    await report(
        api_client, session, setup["mentee_headers"], outcome="join_error", type="join_error"
    )

    assert await reported(db_engine, session["id"]) == {"mentor": None, "mentee": None}


@pytest.mark.usefixtures("door")
async def test_a_stranger_s_report_is_not_found_and_writes_nothing(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    _, session, _ = await a_daily_call(api_client, db_engine, "report-owner")
    other = await a_mentor_on(db_engine, "report-stranger", "daily")

    refused = await api_client.post(
        report_url(session),
        headers=other["mentee_headers"],
        json={"outcome": "join_error", "type": "join_error"},
    )

    assert refused.status_code == 404, refused.text
    assert await reported(db_engine, session["id"]) == {"mentor": None, "mentee": None}


@pytest.mark.usefixtures("door")
async def test_an_unknown_type_is_refused(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    setup, session, _ = await a_daily_call(api_client, db_engine, "report-unknown")

    refused = await api_client.post(
        report_url(session),
        headers=setup["mentee_headers"],
        json={"outcome": "join_error", "type": "made_up"},
    )

    assert refused.status_code == 422, refused.text


@pytest.mark.usefixtures("door")
async def test_too_many_reports_are_refused(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    setup, session, _ = await a_daily_call(api_client, db_engine, "report-flood")
    for _ in range(30):
        await report(api_client, session, setup["mentee_headers"], outcome="left")

    refused = await api_client.post(
        report_url(session), headers=setup["mentee_headers"], json={"outcome": "left"}
    )

    assert refused.status_code == 429, refused.text
    assert "retry-after" in refused.headers


async def test_a_reported_failure_lets_the_other_party_move_to_meet(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, door: FakeDoor
) -> None:
    """The report is the move's evidence too: one rule for the offer and the move."""
    del door
    setup, session, _ = await a_daily_call(api_client, db_engine, "report-move")
    await report(
        api_client, session, setup["mentee_headers"], outcome="join_error", type="join_error"
    )

    moved = await api_client.post(
        f"/api/v1/sessions/{session['id']}/move-to-meet", headers=setup["mentor_headers"]
    )

    assert moved.status_code == 200, moved.text


async def test_a_new_attempt_clears_a_blocked_camera_report(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, door: FakeDoor
) -> None:
    """Fixed in the site settings and reloaded: the next attempt starts clean."""
    del door
    setup, session, _ = await a_daily_call(api_client, db_engine, "report-cam-fixed")
    await report(
        api_client, session, setup["mentee_headers"], outcome="join_error", type="cam_blocked_site"
    )

    issued = await api_client.post(token_url(session), headers=setup["mentee_headers"])

    assert issued.status_code == 200, issued.text
    assert await reported(db_engine, session["id"]) == {"mentor": None, "mentee": None}
    assert await trouble(api_client, setup, session["id"]) == (False, False)


async def test_a_new_attempt_keeps_a_failure_to_get_in(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, door: FakeDoor
) -> None:
    """Only the camera report: a failure to get in waits for a join."""
    del door
    setup, session, _ = await a_daily_call(api_client, db_engine, "report-retry")
    await report(
        api_client, session, setup["mentee_headers"], outcome="join_error", type="join_error"
    )

    await api_client.post(token_url(session), headers=setup["mentee_headers"])

    assert (await reported(db_engine, session["id"]))["mentee"] == "join_error"


@pytest.mark.usefixtures("door")
async def test_a_report_before_arrivals_open_is_not_kept(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine
) -> None:
    """A page opened early fails; once the window opens nobody is flagged."""
    setup = await a_mentor_on(db_engine, "report-early", "daily")
    session = await started(db_engine, api_client, setup, minutes_ago=-30)

    await report(
        api_client, session, setup["mentee_headers"], outcome="join_error", type="join_error"
    )
    await move_start(db_engine, session["id"], 2)

    assert await reported(db_engine, session["id"]) == {"mentor": None, "mentee": None}
    assert await trouble(api_client, setup, session["id"]) == (False, False)


async def test_too_many_tokens_are_refused(
    api_client: httpx.AsyncClient, db_engine: AsyncEngine, door: FakeDoor
) -> None:
    setup, session, _ = await a_daily_call(api_client, db_engine, "token-flood")
    for _ in range(30):
        await api_client.post(token_url(session), headers=setup["mentee_headers"])

    refused = await api_client.post(token_url(session), headers=setup["mentee_headers"])

    assert refused.status_code == 429, refused.text
    assert len(door.tokens) == 30
