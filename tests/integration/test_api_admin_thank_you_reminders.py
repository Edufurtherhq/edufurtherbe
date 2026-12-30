"""An admin reminds mentees to record their thank-you (decision 372).

**What carries weight**: the gate, the 24-hour rule counting the automation's
own reminders sent or due, that only an open `invited` invite is reminded,
that each invite is claimed and committed before its send so two admins send
one reminder and a cancelled request leaves at most one claim unsent, that a
reminder which surely did not go out leaves the invite as if never tried, and
that one which may have gone out keeps its claim.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import until_blocked
from tests.integration.helpers.api_admin_credit_reads import an_admin
from tests.integration.helpers.api_admin_credits import a_user
from tests.integration.thank_you_fakes import (  # noqa: F401 - wired_fixture is a fixture
    AUDIENCE_ID,
    Invite,
    Wired,
    an_invite,
    row,
    wired_fixture,
)

from app.core.config import Settings
from app.domain.thank_you_reminders import RemindSkip
from app.infra.clients.emailit_audiences import (
    AudienceOutcome,
    NullAudiences,
    TriggerUnknownError,
)
from app.infra.db.engine import create_session_factory
from app.infra.db.thank_you_video_store import Claimed, claim_reminder
from conftest import PROBLEM_JSON, api_token, bearer

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

LIST = "/api/v1/admin/thank-you-videos"
REMIND = f"{LIST}/remind"
TAG = "ty-remind-thank-you-2026"


async def remind(
    wired: Wired, headers: dict[str, str], *ids: UUID, status: int = 200
) -> dict[str, Any]:
    response = await wired.client.post(
        REMIND, json={"invite_ids": [str(i) for i in ids]}, headers=headers
    )
    assert response.status_code == status, response.text
    body: dict[str, Any] = response.json()
    return body


async def asked(engine: AsyncEngine, invite: Invite, ago: dt.timedelta) -> None:
    """The invite as if the ask went out ``ago``."""
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE thank_you_video_invites "
                "SET created_at = now() - CAST(:ago AS interval) WHERE id = :i"
            ),
            {"ago": ago, "i": invite.id},
        )


async def listed_item(wired: Wired, headers: dict[str, str], invite: Invite) -> dict[str, Any]:
    response = await wired.client.get(LIST, headers=headers)
    assert response.status_code == 200, response.text
    return next(i for i in response.json()["data"] if i["id"] == str(invite.id))


async def test_a_caller_without_a_token_is_refused(wired: Wired, db_engine: AsyncEngine) -> None:
    invite = await an_invite(db_engine)

    response = await wired.client.post(REMIND, json={"invite_ids": [str(invite.id)]})

    assert response.status_code == 401
    assert wired.audiences.calls == []


@pytest.mark.parametrize("revoked", [False, True])
async def test_a_caller_without_a_live_grant_gets_404_and_reminds_nobody(
    wired: Wired, db_engine: AsyncEngine, revoked: bool
) -> None:
    auth = uuid4()
    await a_user(db_engine, auth, role="super_admin" if revoked else None, revoked=revoked)
    invite = await an_invite(db_engine)

    await remind(wired, bearer(api_token(auth)), invite.id, status=404)

    assert wired.audiences.calls == []
    assert (await row(db_engine, invite.id))["reminded_at"] is None


@pytest.mark.parametrize("role", ["limited_access", "mentor_approval", "super_admin"])
async def test_an_admin_reminds_an_invited_mentee_through_the_tag(
    wired: Wired, db_engine: AsyncEngine, role: str
) -> None:
    headers = await an_admin(db_engine, role)
    invite = await an_invite(db_engine)

    response = await wired.client.post(
        REMIND, json={"invite_ids": [str(invite.id)]}, headers=headers
    )

    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.json() == {"sent": [str(invite.id)], "skipped": []}
    assert wired.audiences.retagged == [(invite.mentee_email, TAG)]
    assert wired.audiences.retag_audiences == [AUDIENCE_ID]
    stamped = (await row(db_engine, invite.id))["reminded_at"]
    assert stamped is not None
    item = await listed_item(wired, headers, invite)
    assert dt.datetime.fromisoformat(item["last_reminded_at"]) == stamped
    assert invite.token not in response.text


async def test_a_second_reminder_inside_a_day_is_skipped(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine)
    await remind(wired, headers, invite.id)

    body = await remind(wired, headers, invite.id)

    assert body == {"sent": [], "skipped": [{"id": str(invite.id), "reason": "reminded_recently"}]}
    assert len(wired.audiences.retagged) == 1


async def test_a_day_after_the_last_reminder_another_may_go(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine)
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE thank_you_video_invites SET reminded_at = now() - interval '24 hours' "
                "WHERE id = :i"
            ),
            {"i": invite.id},
        )

    assert (await remind(wired, headers, invite.id))["sent"] == [str(invite.id)]


async def test_the_automations_own_reminder_counts_toward_the_day(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    headers = await an_admin(db_engine)
    recent, older = await an_invite(db_engine), await an_invite(db_engine)
    await asked(db_engine, recent, dt.timedelta(days=3, hours=1))
    await asked(db_engine, older, dt.timedelta(days=4, hours=1))

    body = await remind(wired, headers, recent.id, older.id)

    assert body == {
        "sent": [str(older.id)],
        "skipped": [{"id": str(recent.id), "reason": "reminded_recently"}],
    }
    item = await listed_item(wired, headers, recent)
    created = dt.datetime.fromisoformat(item["created_at"])
    assert dt.datetime.fromisoformat(item["last_reminded_at"]) == created + dt.timedelta(days=3)


async def test_an_automatic_reminder_due_within_the_day_refuses_too(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    """At day 2 and 20 hours the automation's day-3 reminder is 4 hours off."""
    headers = await an_admin(db_engine)
    due = await an_invite(db_engine)
    await asked(db_engine, due, dt.timedelta(days=2, hours=20))

    body = await remind(wired, headers, due.id)

    assert body == {"sent": [], "skipped": [{"id": str(due.id), "reason": "reminded_recently"}]}
    assert wired.audiences.calls == []
    assert (await listed_item(wired, headers, due))["last_reminded_at"] is None


async def test_a_consented_invite_still_invited_counts_the_automation(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    """The automation exits on the `video-received` tag, when the clip is ready,
    so a reminder after consent but before the clip was still sent."""
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine)
    await asked(db_engine, invite, dt.timedelta(days=3, hours=1))
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE thank_you_video_invites SET consent_at = now() - interval '2 days', "
                "consent_version = 'v0' WHERE id = :i"
            ),
            {"i": invite.id},
        )

    body = await remind(wired, headers, invite.id)

    assert body["skipped"] == [{"id": str(invite.id), "reason": "reminded_recently"}]
    item = await listed_item(wired, headers, invite)
    created = dt.datetime.fromisoformat(item["created_at"])
    assert dt.datetime.fromisoformat(item["last_reminded_at"]) == created + dt.timedelta(days=3)


async def test_a_new_invite_was_never_reminded(wired: Wired, db_engine: AsyncEngine) -> None:
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine)

    assert (await listed_item(wired, headers, invite))["last_reminded_at"] is None


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"status": "uploaded"}, "not_invited"),
        ({"status": "approved"}, "not_invited"),
        ({"status": "withdrawn"}, "not_invited"),
        ({"expires_in": dt.timedelta(seconds=-1)}, "expired"),
        ({"mentee_deleted": True}, "not_found"),
    ],
)
async def test_only_an_open_invited_invite_is_reminded(
    wired: Wired, db_engine: AsyncEngine, kwargs: dict[str, Any], reason: str
) -> None:
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine, **kwargs)

    body = await remind(wired, headers, invite.id)

    assert body == {"sent": [], "skipped": [{"id": str(invite.id), "reason": reason}]}
    assert wired.audiences.calls == []
    assert (await row(db_engine, invite.id))["reminded_at"] is None


async def test_an_unknown_id_is_skipped_and_the_rest_are_sent_once_in_order(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    headers = await an_admin(db_engine)
    first, second = await an_invite(db_engine), await an_invite(db_engine)
    unknown = uuid4()

    body = await remind(wired, headers, second.id, unknown, first.id, second.id)

    assert body == {
        "sent": [str(second.id), str(first.id)],
        "skipped": [{"id": str(unknown), "reason": "not_found"}],
    }
    assert [email for email, _ in wired.audiences.retagged] == [
        second.mentee_email,
        first.mentee_email,
    ]


async def test_an_opted_out_mentee_is_skipped_and_the_stamp_put_back(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine)
    wired.audiences.outcome = AudienceOutcome.SKIPPED_UNSUBSCRIBED

    body = await remind(wired, headers, invite.id)

    assert body == {"sent": [], "skipped": [{"id": str(invite.id), "reason": "opted_out"}]}
    assert (await row(db_engine, invite.id))["reminded_at"] is None


@pytest.mark.parametrize(
    # Outside production an unlisted mentee has no contact it may reach (decision 378).
    "outcome",
    [AudienceOutcome.NO_CONTACT, AudienceOutcome.SKIPPED_OUTSIDE_PRODUCTION],
)
async def test_a_mentee_with_no_emailit_contact_is_skipped_and_the_stamp_put_back(
    wired: Wired, db_engine: AsyncEngine, outcome: AudienceOutcome
) -> None:
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine)
    wired.audiences.outcome = outcome

    body = await remind(wired, headers, invite.id)

    assert body == {"sent": [], "skipped": [{"id": str(invite.id), "reason": "no_contact"}]}
    assert (await row(db_engine, invite.id))["reminded_at"] is None


async def test_a_send_that_may_have_started_keeps_its_claim(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    """The final tag call failed: Emailit may have applied it, so the day's
    rule must still hold and an admin may not send a second one at once."""
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine)
    wired.audiences.fail_all = True
    wired.audiences.error = TriggerUnknownError("EmailitError")

    body = await remind(wired, headers, invite.id)

    assert body == {"sent": [], "skipped": [{"id": str(invite.id), "reason": "send_unknown"}]}
    assert (await row(db_engine, invite.id))["reminded_at"] is not None
    wired.audiences.fail_all = False
    again = await remind(wired, headers, invite.id)
    assert again["skipped"] == [{"id": str(invite.id), "reason": "reminded_recently"}]


async def test_a_failed_send_is_reported_and_may_be_retried(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine)
    wired.audiences.fail_all = True

    body = await remind(wired, headers, invite.id)

    assert body == {"sent": [], "skipped": [{"id": str(invite.id), "reason": "send_failed"}]}
    assert (await row(db_engine, invite.id))["reminded_at"] is None
    wired.audiences.fail_all = False
    assert (await remind(wired, headers, invite.id))["sent"] == [str(invite.id)]


async def test_without_emailit_it_is_a_503_and_nothing_is_stamped(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine)
    wired.app.state.audiences = NullAudiences()

    response = await wired.client.post(
        REMIND, json={"invite_ids": [str(invite.id)]}, headers=headers
    )

    assert response.status_code == 503, response.text
    assert response.headers["content-type"] == PROBLEM_JSON
    assert response.json()["type"] == "/problems/reminders-unavailable"
    assert (await row(db_engine, invite.id))["reminded_at"] is None


async def test_without_the_campaign_audience_it_is_a_503(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    headers = await an_admin(db_engine)
    invite = await an_invite(db_engine)
    wired.app.state.settings = Settings(_env_file=None)

    response = await wired.client.post(
        REMIND, json={"invite_ids": [str(invite.id)]}, headers=headers
    )

    assert response.status_code == 503, response.text
    assert response.json()["type"] == "/problems/reminders-unavailable"
    assert wired.audiences.calls == []


class Aborted(BaseException):
    """Stands in for a request cancelled mid-send: not an `Exception`, so no
    handler on the way catches it."""


async def test_a_cancelled_request_leaves_only_the_invite_in_flight_claimed(
    wired: Wired, db_engine: AsyncEngine
) -> None:
    headers = await an_admin(db_engine)
    done, in_flight, untried = [await an_invite(db_engine) for _ in range(3)]
    wired.audiences.fail_at_call = 2
    wired.audiences.error = Aborted()

    with pytest.raises(Aborted):
        await remind(wired, headers, done.id, in_flight.id, untried.id)

    assert (await row(db_engine, done.id))["reminded_at"] is not None
    assert (await row(db_engine, in_flight.id))["reminded_at"] is not None
    assert (await row(db_engine, untried.id))["reminded_at"] is None


@pytest.mark.parametrize(
    "body",
    [
        {"invite_ids": []},
        {"invite_ids": [str(uuid4()) for _ in range(101)]},
        {"invite_ids": ["not-a-uuid"]},
        {"invite_ids": [str(uuid4())], "force": True},
        {},
    ],
)
async def test_a_malformed_body_is_a_422(
    wired: Wired, db_engine: AsyncEngine, body: dict[str, Any]
) -> None:
    headers = await an_admin(db_engine)

    response = await wired.client.post(REMIND, json=body, headers=headers)

    assert response.status_code == 422
    assert wired.audiences.calls == []


async def test_a_hundred_ids_are_accepted(wired: Wired, db_engine: AsyncEngine) -> None:
    headers = await an_admin(db_engine)

    body = await remind(wired, headers, *[uuid4() for _ in range(100)])

    assert body["sent"] == []
    assert len(body["skipped"]) == 100


@pytest.mark.isolated_db
async def test_a_claim_holds_the_invite_so_two_admins_send_one_reminder(
    db_engine: AsyncEngine,
) -> None:
    """A second admin's claim waits for the first one's commit, then reads its
    stamp and is refused."""
    invite = await an_invite(db_engine)
    factory = create_session_factory(db_engine)
    async with factory() as first, factory() as second:
        claimed = await claim_reminder(first, invite.id)
        assert isinstance(claimed, Claimed)
        assert (claimed.id, claimed.mentee_email, claimed.previous) == (
            invite.id,
            invite.mentee_email,
            None,
        )
        await second.execute(text("SET LOCAL lock_timeout = '200ms'"))
        with pytest.raises(DBAPIError, match="lock timeout"):
            await claim_reminder(second, invite.id)
        await second.rollback()
        waiting = asyncio.ensure_future(claim_reminder(second, invite.id))
        await until_blocked(db_engine, waiting)
        await first.commit()
        assert await waiting is RemindSkip.REMINDED_RECENTLY
        await second.rollback()
    assert (await row(db_engine, invite.id))["reminded_at"] == claimed.stamped


async def test_no_log_line_holds_an_address_or_the_link(
    wired: Wired, db_engine: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    headers = await an_admin(db_engine)
    invite, failing = await an_invite(db_engine), await an_invite(db_engine)
    wired.audiences.fail_for = {failing.mentee_email}

    with caplog.at_level(logging.DEBUG):
        await remind(wired, headers, invite.id, failing.id)

    logged = " ".join(
        str(record.__dict__) for record in caplog.records if record.name.startswith("app.")
    )
    assert "thank-you reminders sent" in logged
    assert "thank-you reminder not sent" in logged
    for secret in (invite.mentee_email, failing.mentee_email, invite.token, failing.token):
        assert secret not in logged
