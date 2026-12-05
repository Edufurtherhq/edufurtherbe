"""Seeding the thank-you invites and pushing them to Emailit (decision 372).

The database is shared with other suites, so each test asserts about the people
it made rather than about every pair the store returns.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import datetime as dt
import hashlib
import logging
from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from scripts import seed_thank_you_invites as script
from scripts.seed_thank_you_invites import run
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from tests.emailit_fakes import FakeAudiences
from tests.integration.factories import add_session

from app.core.config import Settings
from app.domain.thank_you_videos import (
    WAVE_MAX,
    PairStats,
    choose_invites,
    end_of_day,
    send_tag,
)
from app.infra.clients.emailit_audiences import (
    AudienceOutcome,
    EmailitError,
    OptOutRestoreFailedError,
)
from app.infra.db import thank_you_invites
from app.infra.db.demo_seed import DEMO_DOMAIN
from app.infra.db.thank_you_invites import (
    InviteCandidates,
    SeedCampaign,
    campaign_invites,
    create_and_push_invites,
    invite_candidates,
)
from app.infra.etl.cli import EXIT_REFUSED
from conftest import add_user

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

NOW = dt.datetime.now(dt.UTC)
SINCE = NOW - dt.timedelta(days=200)
ORIGIN = "https://app.example.test"
EXPIRES = dt.datetime(2027, 2, 1, tzinfo=dt.UTC)


def campaign(name: str | None = None, wave: str | None = None) -> SeedCampaign:
    return SeedCampaign(
        name=name or f"ty-test-{uuid4()}",
        audience_id="aud_1",
        expires_at=EXPIRES,
        app_base_url=ORIGIN,
        wave=wave,
    )


def factory(engine: AsyncEngine) -> async_sessionmaker[Any]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def person(
    engine: AsyncEngine, role: str, *, first: str | None = "Ada", email: str | None = None
) -> UUID:
    async with engine.begin() as conn:
        return await add_user(
            conn,
            email or f"ty-{role}-{uuid4()}@example.test",
            first_name=first,
            last_name="Obi",
            primary_role=role,
        )


async def session_at(
    engine: AsyncEngine,
    mentor: UUID,
    mentee: UUID,
    starts_at: dt.datetime,
    *,
    status: str = "completed",
    minutes: int = 45,
) -> UUID:
    return await add_session(
        engine, mentor, mentee=mentee, starts_at=starts_at, status=status, minutes=minutes
    )


async def candidates(engine: AsyncEngine, since: dt.datetime = SINCE) -> InviteCandidates:
    async with factory(engine)() as session:
        return await invite_candidates(session, since=since, now=NOW)


def pair_of(found: InviteCandidates, mentor: UUID, mentee: UUID) -> PairStats | None:
    return next(
        (p for p in found.pairs if p.mentor_id == mentor and p.mentee_id == mentee),
        None,
    )


async def sql(engine: AsyncEngine, statement: str, **params: Any) -> None:
    async with engine.begin() as conn:
        await conn.execute(text(statement), params)


async def invites_of(engine: AsyncEngine, mentee: UUID) -> list[dict[str, Any]]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT id, campaign, mentor_id, token_hash, expires_at, status "
                "FROM thank_you_video_invites WHERE mentee_id = :m"
            ),
            {"m": mentee},
        )
        return [dict(r) for r in rows.mappings()]


# --------------------------------------------------------------------------
# The store
# --------------------------------------------------------------------------


async def test_a_pairs_stats_are_read(db_engine: AsyncEngine) -> None:
    mentor, mentee = await person(db_engine, "mentor"), await person(db_engine, "mentee")
    last = NOW - dt.timedelta(days=3)
    await session_at(db_engine, mentor, mentee, last)
    await session_at(db_engine, mentor, mentee, NOW - dt.timedelta(days=30))
    await session_at(db_engine, mentor, mentee, NOW - dt.timedelta(days=400))
    await sql(
        db_engine,
        "INSERT INTO reviews (reviewed_by, reviewed_for, communication_rating, "
        "knowledge_rating, practicality_rating, support_rating, valuable_rating, "
        "nps_recommend_score, public_review) VALUES (:by, :for_, 3, 3, 3, 3, 3, 9, 'Kind.')",
        by=mentee,
        for_=mentor,
    )

    found = await candidates(db_engine)

    pair = pair_of(found, mentor, mentee)
    assert pair == PairStats(
        mentor_id=mentor,
        mentee_id=mentee,
        sessions_in_window=2,
        sessions_all_time=3,
        minutes_all_time=135,
        reviewed=True,
        last_session_at=last,
    )
    assert found.people[mentee].email.startswith("ty-mentee-")
    assert found.people[mentee].first_name == "Ada"
    assert found.people[mentee].last_name == "Obi"
    assert found.people[mentor].first_name == "Ada"


async def test_a_withdrawn_review_does_not_count(db_engine: AsyncEngine) -> None:
    mentor, mentee = await person(db_engine, "mentor"), await person(db_engine, "mentee")
    await session_at(db_engine, mentor, mentee, NOW - dt.timedelta(days=3))
    await sql(
        db_engine,
        "INSERT INTO reviews (reviewed_by, reviewed_for, communication_rating, "
        "knowledge_rating, practicality_rating, support_rating, valuable_rating, "
        "nps_recommend_score, public_review, deleted_at) "
        "VALUES (:by, :for_, 3, 3, 3, 3, 3, 9, 'Kind.', now())",
        by=mentee,
        for_=mentor,
    )

    pair = pair_of(await candidates(db_engine), mentor, mentee)

    assert pair is not None
    assert pair.reviewed is False


async def test_only_completed_sessions_that_have_started_count(db_engine: AsyncEngine) -> None:
    mentor, mentee = await person(db_engine, "mentor"), await person(db_engine, "mentee")
    await session_at(db_engine, mentor, mentee, NOW - dt.timedelta(days=5))
    await session_at(db_engine, mentor, mentee, NOW - dt.timedelta(days=6), status="cancelled")
    await session_at(db_engine, mentor, mentee, NOW - dt.timedelta(days=7), status="no_show")
    await session_at(db_engine, mentor, mentee, NOW + dt.timedelta(days=2))

    pair = pair_of(await candidates(db_engine), mentor, mentee)

    assert pair is not None
    assert (pair.sessions_in_window, pair.sessions_all_time) == (1, 1)


async def test_a_pairs_minutes_are_its_completed_sessions_counted_minutes(
    db_engine: AsyncEngine,
) -> None:
    """All time, the sessions the count reads, each the longer of booked and
    measured (`session_stats.counted_minutes`), as the mentee's dashboard sums."""
    mentor, mentee = await person(db_engine, "mentor"), await person(db_engine, "mentee")
    await session_at(db_engine, mentor, mentee, NOW - dt.timedelta(days=5), minutes=45)
    measured = await session_at(db_engine, mentor, mentee, NOW - dt.timedelta(days=400), minutes=60)
    await sql(db_engine, "UPDATE sessions SET measured_minutes = 75 WHERE id = :s", s=measured)
    shorter = await session_at(db_engine, mentor, mentee, NOW - dt.timedelta(days=9), minutes=30)
    await sql(db_engine, "UPDATE sessions SET measured_minutes = 10 WHERE id = :s", s=shorter)
    for status in ("cancelled", "no_show"):
        await session_at(
            db_engine, mentor, mentee, NOW - dt.timedelta(days=6), status=status, minutes=50
        )
    await session_at(db_engine, mentor, mentee, NOW + dt.timedelta(days=2), minutes=40)

    pair = pair_of(await candidates(db_engine), mentor, mentee)

    assert pair is not None
    assert (pair.sessions_all_time, pair.minutes_all_time) == (3, 45 + 75 + 30)


async def test_a_pair_with_no_completed_session_is_absent(db_engine: AsyncEngine) -> None:
    mentor, mentee = await person(db_engine, "mentor"), await person(db_engine, "mentee")
    await session_at(db_engine, mentor, mentee, NOW - dt.timedelta(days=5), status="cancelled")

    assert pair_of(await candidates(db_engine), mentor, mentee) is None


async def test_the_window_starts_at_its_first_instant(db_engine: AsyncEngine) -> None:
    mentor, mentee = await person(db_engine, "mentor"), await person(db_engine, "mentee")
    await session_at(db_engine, mentor, mentee, SINCE)
    await session_at(db_engine, mentor, mentee, SINCE - dt.timedelta(seconds=1))

    pair = pair_of(await candidates(db_engine), mentor, mentee)

    assert pair is not None
    assert (pair.sessions_in_window, pair.sessions_all_time) == (1, 2)


@pytest.mark.parametrize("who", ["mentor", "mentee"])
async def test_a_deleted_person_is_left_out(db_engine: AsyncEngine, who: str) -> None:
    mentor, mentee = await person(db_engine, "mentor"), await person(db_engine, "mentee")
    await session_at(db_engine, mentor, mentee, NOW - dt.timedelta(days=5))
    gone = mentor if who == "mentor" else mentee
    await sql(db_engine, "UPDATE users SET deleted_at = now() WHERE id = :u", u=gone)

    found = await candidates(db_engine)

    assert pair_of(found, mentor, mentee) is None
    assert gone not in found.people


@pytest.mark.parametrize("who", ["mentor", "mentee"])
async def test_an_internal_account_is_left_out(db_engine: AsyncEngine, who: str) -> None:
    internal = f"ty-{who}-{uuid4()}@{DEMO_DOMAIN}"
    mentor = await person(db_engine, "mentor", email=internal if who == "mentor" else None)
    mentee = await person(db_engine, "mentee", email=internal if who == "mentee" else None)
    await session_at(db_engine, mentor, mentee, NOW - dt.timedelta(days=5))

    assert pair_of(await candidates(db_engine), mentor, mentee) is None


# --------------------------------------------------------------------------
# The writer
# --------------------------------------------------------------------------


async def a_chosen_pair(
    engine: AsyncEngine, *, mentor_first: str | None = "Grace"
) -> tuple[list[PairStats], InviteCandidates, UUID, UUID]:
    mentor = await person(engine, "mentor", first=mentor_first)
    mentee = await person(engine, "mentee", first="Tobi")
    await sql(engine, "UPDATE users SET slug = :s WHERE id = :u", s=f"grace-{mentor.hex}", u=mentor)
    await session_at(engine, mentor, mentee, NOW - dt.timedelta(days=5))
    found = await candidates(engine)
    pair = pair_of(found, mentor, mentee)
    assert pair is not None
    return [pair], found, mentor, mentee


async def seed(
    engine: AsyncEngine, chosen: list[PairStats], found: InviteCandidates, **kw: Any
) -> Any:
    audiences = kw.pop("audiences")
    kw.setdefault("reaches", None)  # production: nothing held back
    return await create_and_push_invites(
        factory(engine), chosen, found.people, audiences=audiences, **kw
    )


async def test_an_invite_is_created_and_pushed(db_engine: AsyncEngine) -> None:
    chosen, found, mentor, mentee = await a_chosen_pair(db_engine)
    audiences, run_of = FakeAudiences(), campaign()

    report = await seed(db_engine, chosen, found, audiences=audiences, campaign=run_of)

    assert dataclasses.asdict(report) == {
        "created": 1,
        "already_invited": 0,
        "unsubscribed": 0,
        "outside_production": 0,
        "failed": 0,
        "no_mentor_name": 0,
        "manual_restore": [],
        "manual_cleanup": [],
        "trigger_unknown": [],
    }
    [invite] = await invites_of(db_engine, mentee)
    assert invite["campaign"] == run_of.name
    assert invite["mentor_id"] == mentor
    assert invite["status"] == "invited"
    assert invite["expires_at"] == EXPIRES
    [contact] = audiences.contacts
    email = found.people[mentee].email
    assert contact.email == email
    assert (contact.first_name, contact.last_name) == ("Tobi", "Obi")
    link = contact.custom_fields["upload_link"]
    assert link.startswith(f"{ORIGIN}/thank-you/")
    token = link.removeprefix(f"{ORIGIN}/thank-you/")
    # Stored only as its 32-byte SHA-256: the token itself is nowhere in the row.
    assert bytes(invite["token_hash"]) == hashlib.sha256(token.encode()).digest()
    assert len(invite["token_hash"]) == 32
    assert token.encode() not in bytes(invite["token_hash"])
    assert contact.custom_fields["mentor_first_name"] == "Grace"
    assert contact.custom_fields["campaign"] == run_of.name
    assert contact.custom_fields["session_count"] == "1"
    assert contact.custom_fields["session_minutes"] == "45"
    assert contact.custom_fields["sessions_text"] == "1 session"
    assert contact.custom_fields["minutes_text"] == "45 minutes"
    assert audiences.added == [(email, "aud_1")]
    assert audiences.tags == [
        (email, (f"ty-mentor-grace-{mentor.hex}", f"ty-{run_of.name}")),
        (email, (send_tag(run_of.name),)),
    ]
    # The automation's trigger is the very last call.
    assert audiences.calls == ["upsert_contact", "add_to_audience", "add_tags", "add_tags"]


async def test_the_invite_is_committed_before_anything_reaches_emailit(
    db_engine: AsyncEngine,
) -> None:
    """Nothing is sent for an invite the database does not yet hold."""
    chosen, found, _, mentee = await a_chosen_pair(db_engine)
    loop = asyncio.get_running_loop()
    seen: list[int] = []

    class Watching(FakeAudiences):
        def upsert_contact(self, contact: Any) -> None:
            # Called in a worker thread: read the table on the test's loop.
            rows = asyncio.run_coroutine_threadsafe(invites_of(db_engine, mentee), loop)
            seen.append(len(rows.result()))
            super().upsert_contact(contact)

    await seed(db_engine, chosen, found, audiences=Watching(), campaign=campaign())

    assert seen == [1]


async def test_a_rerun_creates_and_pushes_nothing_new(db_engine: AsyncEngine) -> None:
    chosen, found, _, mentee = await a_chosen_pair(db_engine)
    run_of = campaign()
    await seed(db_engine, chosen, found, audiences=FakeAudiences(), campaign=run_of)
    [before] = await invites_of(db_engine, mentee)
    again = FakeAudiences()

    report = await seed(db_engine, chosen, found, audiences=again, campaign=run_of)

    assert (report.created, report.already_invited) == (0, 1)
    assert again.contacts == again.added == again.tags == []
    assert await invites_of(db_engine, mentee) == [before]


async def test_another_campaign_invites_again(db_engine: AsyncEngine) -> None:
    chosen, found, _, mentee = await a_chosen_pair(db_engine)
    await seed(db_engine, chosen, found, audiences=FakeAudiences(), campaign=campaign())

    report = await seed(db_engine, chosen, found, audiences=FakeAudiences(), campaign=campaign())

    assert report.created == 1
    assert len(await invites_of(db_engine, mentee)) == 2


@pytest.mark.parametrize("step", [1, 2, 3], ids=["upsert", "audience", "tags"])
async def test_a_failure_before_the_trigger_leaves_no_invite_and_a_rerun_mints_a_fresh_link(
    db_engine: AsyncEngine, step: int
) -> None:
    """The invite is committed first and deleted again if an Emailit step
    before the trigger fails, so the re-run creates it with a new token and
    overwrites the link."""
    chosen, found, _, mentee = await a_chosen_pair(db_engine)
    run_of = campaign()
    failing = FakeAudiences(fail_at_call=step)

    report = await seed(db_engine, chosen, found, audiences=failing, campaign=run_of)

    assert (report.created, report.failed, report.manual_cleanup) == (0, 1, [])
    assert report.trigger_unknown == []
    assert await invites_of(db_engine, mentee) == []
    assert len(failing.calls) == step
    # Neither this campaign's trigger nor any wave's went out before the failure.
    sent = [tag for _, tags in failing.tags for tag in tags]
    assert not any(tag.startswith(send_tag(run_of.name)) for tag in sent)

    retry = FakeAudiences()
    report = await seed(db_engine, chosen, found, audiences=retry, campaign=run_of)

    assert (report.created, report.failed) == (1, 0)
    [invite] = await invites_of(db_engine, mentee)
    link = retry.contacts[0].custom_fields["upload_link"]
    token = link.rsplit("/", 1)[1]
    assert bytes(invite["token_hash"]) == hashlib.sha256(token.encode()).digest()
    assert all(c.custom_fields["upload_link"] != link for c in failing.contacts)
    assert retry.tags[-1][1] == (send_tag(run_of.name),)


async def test_a_failed_trigger_keeps_the_invite_and_is_never_pushed_again(
    db_engine: AsyncEngine,
) -> None:
    """Emailit may have applied the trigger tag and started the email, so the
    link must keep working: the invite stays, is reported, and a re-run skips it."""
    chosen, found, _, mentee = await a_chosen_pair(db_engine)
    run_of = campaign()
    failing = FakeAudiences(fail_at_call=4)

    report = await seed(db_engine, chosen, found, audiences=failing, campaign=run_of)

    [invite] = await invites_of(db_engine, mentee)
    assert report.trigger_unknown == [invite["id"]]
    assert (report.created, report.failed, report.manual_cleanup) == (0, 0, [])
    token = failing.contacts[0].custom_fields["upload_link"].rsplit("/", 1)[1]
    assert bytes(invite["token_hash"]) == hashlib.sha256(token.encode()).digest()

    again = FakeAudiences()
    report = await seed(db_engine, chosen, found, audiences=again, campaign=run_of)

    assert report.already_invited == 1
    assert again.calls == []
    assert await invites_of(db_engine, mentee) == [invite]


async def test_apply_names_an_unknown_trigger_by_invite_id_only(
    db_engine: AsyncEngine,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, found, _, mentee = await a_chosen_pair(db_engine)
    email = found.people[mentee].email
    run_of = campaign()
    trigger = send_tag(run_of.name)

    class TriggerFails(FakeAudiences):
        def add_tags(self, address: str, tags: Any) -> None:
            if address == email and trigger in tags:
                raise EmailitError("emailit POST failed with 500")
            super().add_tags(address, tags)

    code = await run(
        engine=db_engine,
        audiences=TriggerFails(),
        apply=True,
        campaign=run_of,
        window_months=18,
        top=5,
        now=NOW,
        reaches=None,
    )

    out = capsys.readouterr().out
    [invite] = await invites_of(db_engine, mentee)
    check = (
        f"check in Emailit whether {trigger} was applied; if not, add it by hand; "
        "do not re-run for this person"
    )
    assert f"{invite['id']}: {check}" in out
    assert email not in out
    assert code == 2


async def test_an_invite_that_cannot_be_deleted_is_reported_for_cleanup(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    chosen, found, _, mentee = await a_chosen_pair(db_engine)

    async def refused(*_: Any) -> None:
        raise OperationalError("DELETE", {}, Exception("connection lost"))

    monkeypatch.setattr(thank_you_invites, "_forget_invite", refused)

    report = await seed(
        db_engine, chosen, found, audiences=FakeAudiences(fail_at_call=2), campaign=campaign()
    )

    [invite] = await invites_of(db_engine, mentee)
    assert report.failed == 1
    assert report.manual_cleanup == [invite["id"]]


async def test_an_opt_out_emailit_undid_is_reported_and_never_pushed_again(
    db_engine: AsyncEngine,
) -> None:
    """A person must restore it by hand; the invite stays, so no re-run pushes
    the mentee again."""
    chosen, found, _, mentee = await a_chosen_pair(db_engine)
    run_of = campaign()
    audiences = FakeAudiences(fail_at_call=2, error=OptOutRestoreFailedError("by hand"))

    report = await seed(db_engine, chosen, found, audiences=audiences, campaign=run_of)

    assert report.manual_restore == [mentee]
    assert (report.created, report.failed) == (0, 0)
    assert len(await invites_of(db_engine, mentee)) == 1
    assert audiences.tags == []

    again = FakeAudiences()
    report = await seed(db_engine, chosen, found, audiences=again, campaign=run_of)

    assert report.already_invited == 1
    assert again.calls == []


async def test_one_failure_does_not_stop_the_rest(db_engine: AsyncEngine) -> None:
    first, found_first, _, failing = await a_chosen_pair(db_engine)
    second, found_second, _, passing = await a_chosen_pair(db_engine)
    people = {**found_first.people, **found_second.people}
    audiences = FakeAudiences(fail_for=[people[failing].email])

    report = await create_and_push_invites(
        factory(db_engine),
        first + second,
        people,
        audiences=audiences,
        campaign=campaign(),
        reaches=None,
    )

    assert (report.created, report.failed) == (1, 1)
    assert await invites_of(db_engine, failing) == []
    assert len(await invites_of(db_engine, passing)) == 1


async def test_an_opted_out_mentee_keeps_the_invite_and_is_reported(
    db_engine: AsyncEngine,
) -> None:
    chosen, found, _, mentee = await a_chosen_pair(db_engine)
    audiences = FakeAudiences(outcome=AudienceOutcome.SKIPPED_UNSUBSCRIBED)

    report = await seed(db_engine, chosen, found, audiences=audiences, campaign=campaign())

    assert (report.created, report.unsubscribed) == (1, 1)
    assert len(await invites_of(db_engine, mentee)) == 1
    # No tags, so the automation never starts for them.
    assert audiences.tags == []


async def test_outside_production_an_unlisted_mentee_gets_no_invite(
    db_engine: AsyncEngine,
) -> None:
    """No link is minted for somebody the guard would not reach (decision 378):
    an invite nobody could be sent, kept, would block a later real one."""
    chosen, found, _, mentee = await a_chosen_pair(db_engine)
    audiences = FakeAudiences()

    report = await seed(
        db_engine,
        chosen,
        found,
        audiences=audiences,
        campaign=campaign(),
        reaches=lambda _address: False,
    )

    assert (report.created, report.outside_production) == (0, 1)
    assert await invites_of(db_engine, mentee) == []
    assert audiences.calls == []


async def test_outside_production_a_listed_mentee_is_invited(db_engine: AsyncEngine) -> None:
    chosen, found, _, mentee = await a_chosen_pair(db_engine)
    listed = found.people[mentee].email

    report = await seed(
        db_engine,
        chosen,
        found,
        audiences=FakeAudiences(),
        campaign=campaign(),
        reaches=lambda address: address == listed,
    )

    assert (report.created, report.outside_production) == (1, 0)
    assert len(await invites_of(db_engine, mentee)) == 1


async def test_without_emailit_configured_nothing_is_kept(db_engine: AsyncEngine) -> None:
    chosen, found, _, mentee = await a_chosen_pair(db_engine)
    audiences = FakeAudiences(outcome=AudienceOutcome.NOT_CONFIGURED)

    report = await seed(db_engine, chosen, found, audiences=audiences, campaign=campaign())

    assert (report.created, report.failed) == (0, 1)
    assert await invites_of(db_engine, mentee) == []


async def test_a_mentor_without_a_first_name_is_held_back(db_engine: AsyncEngine) -> None:
    chosen, found, _, mentee = await a_chosen_pair(db_engine, mentor_first=None)
    audiences = FakeAudiences()

    report = await seed(db_engine, chosen, found, audiences=audiences, campaign=campaign())

    assert (report.created, report.no_mentor_name) == (0, 1)
    assert await invites_of(db_engine, mentee) == []
    assert audiences.contacts == []


async def test_the_token_is_never_logged(
    db_engine: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    chosen, found, _, _ = await a_chosen_pair(db_engine)
    failing, run_of = FakeAudiences(fail_all=True), campaign()
    await seed(db_engine, chosen, found, audiences=failing, campaign=run_of)
    audiences = FakeAudiences()

    await seed(db_engine, chosen, found, audiences=audiences, campaign=run_of)

    token = audiences.contacts[0].custom_fields["upload_link"].rsplit("/", 1)[1]
    assert caplog.records, "nothing was logged, so the check would be vacuous"
    assert token not in caplog.text
    assert found.people[chosen[0].mentee_id].email not in caplog.text


async def test_campaign_invites_maps_each_mentee_to_their_mentor(
    db_engine: AsyncEngine,
) -> None:
    chosen, found, mentor, mentee = await a_chosen_pair(db_engine)
    run_of = campaign()
    await seed(db_engine, chosen, found, audiences=FakeAudiences(), campaign=run_of)

    async with factory(db_engine)() as session:
        assert await campaign_invites(session, run_of.name) == {mentee: mentor}
        assert mentee not in await campaign_invites(session, campaign().name)


# --------------------------------------------------------------------------
# The script
# --------------------------------------------------------------------------


async def test_the_dry_run_prints_counts_and_no_mentee(
    db_engine: AsyncEngine, capsys: pytest.CaptureFixture[str]
) -> None:
    chosen, found, _, mentee = await a_chosen_pair(db_engine)
    assert choose_invites(chosen) == chosen
    audiences = FakeAudiences()

    run_of = campaign()
    code = await run(
        engine=db_engine,
        audiences=audiences,
        apply=False,
        campaign=run_of,
        window_months=18,
        top=5,
        now=NOW,
        reaches=None,
    )

    out = capsys.readouterr().out
    assert code == 0
    assert "pairs found" in out
    assert "mentees assigned" in out
    assert f"trigger tag          {send_tag(run_of.name)}\n" in out
    assert "Grace" in out
    assert "dry run" in out
    assert found.people[mentee].email not in out
    assert "Tobi" not in out
    assert audiences.contacts == []
    assert await invites_of(db_engine, mentee) == []


def args(**kw: Any) -> argparse.Namespace:
    defaults = {
        "apply": True,
        "audience_id": "aud_1",
        "campaign": f"ty-test-{uuid4()}",
        "expires": dt.date(2027, 1, 31),
        "window_months": 18,
        "top": 5,
        "wave": None,
    }
    return argparse.Namespace(**{**defaults, **kw})


def settings_with(
    *, key: str | None = "k", origin: str | None = ORIGIN, expires_on: dt.date | None = None
) -> Settings:
    base = Settings(_env_file=None)  # type: ignore[call-arg]
    return base.model_copy(
        update={
            "emailit_api_key": SecretStr(key) if key else None,
            "app_base_url": origin,
            "thank_you_expires_on": expires_on,
        }
    )


def recorded_run(monkeypatch: pytest.MonkeyPatch, configured: Settings) -> dict[str, Any]:
    """`_main` against ``configured``, with `run` replaced by a recorder."""
    monkeypatch.setattr(script, "get_settings", lambda: configured)

    class Engine:
        async def dispose(self) -> None:
            return None

    monkeypatch.setattr(script, "create_database_engine", lambda _s: Engine())
    given: dict[str, Any] = {}

    async def recorded(**kw: Any) -> int:
        given.update(kw)
        return 0

    monkeypatch.setattr(script, "run", recorded)
    return given


@pytest.mark.parametrize(
    ("given", "settings"),
    [({"audience_id": None}, {}), ({}, {"key": None}), ({}, {"origin": None})],
    ids=["no-audience", "no-emailit", "no-origin"],
)
async def test_apply_is_refused_without_what_it_needs(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    given: dict[str, Any],
    settings: dict[str, Any],
) -> None:
    monkeypatch.setattr(script, "get_settings", lambda: settings_with(**settings))

    def no_database(*_: Any) -> None:
        raise AssertionError("a refused run must not reach the database")

    monkeypatch.setattr(script, "create_database_engine", no_database)

    assert await script._main(args(**given)) == EXIT_REFUSED
    assert "--apply needs" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("flag", "setting", "expected"),
    [
        (None, dt.date(2027, 2, 28), dt.date(2027, 2, 28)),
        (dt.date(2027, 3, 15), dt.date(2027, 2, 28), dt.date(2027, 3, 15)),
        (dt.date(2027, 3, 15), None, dt.date(2027, 3, 15)),
    ],
    ids=["setting", "flag-overrides", "flag-alone"],
)
async def test_the_links_expire_at_the_end_of_the_flag_s_day_else_the_setting_s(
    monkeypatch: pytest.MonkeyPatch,
    flag: dt.date | None,
    setting: dt.date | None,
    expected: dt.date,
) -> None:
    given = recorded_run(monkeypatch, settings_with(expires_on=setting))

    assert await script._main(args(expires=flag)) == 0
    assert given["campaign"].expires_at == end_of_day(expected)


async def test_apply_is_refused_without_a_link_expiry(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """No built-in default: a stale one would send live links that die early."""
    given = recorded_run(monkeypatch, settings_with(expires_on=None))

    assert await script._main(args(expires=None)) == EXIT_REFUSED
    assert "--apply needs --expires or THANK_YOU_EXPIRES_ON" in capsys.readouterr().out
    assert given == {}


async def test_the_dry_run_needs_no_link_expiry(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    given = recorded_run(monkeypatch, settings_with(expires_on=None))

    assert await script._main(args(apply=False, expires=None)) == 0
    assert given["campaign"].expires_at is None
    given["engine"] = db_engine
    await run(**given)
    assert "links stop at        unset: --apply refuses" in capsys.readouterr().out


async def test_no_invite_is_written_without_a_link_expiry(db_engine: AsyncEngine) -> None:
    chosen, found, _, mentee = await a_chosen_pair(db_engine)
    audiences = FakeAudiences()
    undated = dataclasses.replace(campaign(), expires_at=None)

    with pytest.raises(ValueError, match="expiry"):
        await seed(db_engine, chosen, found, audiences=audiences, campaign=undated)

    assert await invites_of(db_engine, mentee) == []
    assert audiences.calls == []


async def test_the_dry_run_prints_the_day_the_links_stop(
    db_engine: AsyncEngine, capsys: pytest.CaptureFixture[str]
) -> None:
    await run(
        engine=db_engine,
        audiences=FakeAudiences(),
        apply=False,
        campaign=campaign(),
        window_months=18,
        top=5,
        now=NOW,
        reaches=None,
    )

    assert "links stop at        2027-02-01 00:00 UTC" in capsys.readouterr().out


@pytest.mark.parametrize("environment", ["staging", "production"])
async def test_the_script_seeds_behind_this_environment_s_guard(
    monkeypatch: pytest.MonkeyPatch, environment: str
) -> None:
    """Outside production the run is given `recipient_guard` (decision 378)."""
    configured = settings_with().model_copy(update={"environment": environment})
    monkeypatch.setattr(script, "get_settings", lambda: configured)

    class Engine:
        async def dispose(self) -> None:
            return None

    monkeypatch.setattr(script, "create_database_engine", lambda _s: Engine())
    given: dict[str, Any] = {}

    async def recorded(**kw: Any) -> int:
        given.update(kw)
        return 0

    monkeypatch.setattr(script, "run", recorded)

    await script._main(args())

    reaches = given["reaches"]
    if environment == "production":
        assert reaches is None
    else:
        assert reaches is not None and not reaches("real.person@example.org")


async def test_apply_prints_no_address_and_no_token(
    db_engine: AsyncEngine, capsys: pytest.CaptureFixture[str]
) -> None:
    _, found, _, mentee = await a_chosen_pair(db_engine)
    audiences = FakeAudiences()

    await run(
        engine=db_engine,
        audiences=audiences,
        apply=True,
        campaign=campaign(),
        window_months=18,
        top=5,
        now=NOW,
        reaches=None,
    )

    out = capsys.readouterr().out
    assert "created" in out
    assert len(await invites_of(db_engine, mentee)) == 1
    assert audiences.contacts, "nothing was pushed, so the check would be vacuous"
    for contact in audiences.contacts:
        assert contact.email not in out
        assert contact.custom_fields["upload_link"].rsplit("/", 1)[1] not in out
    assert found.people[mentee].email not in out


async def test_apply_names_a_restore_by_mentee_id_only(
    db_engine: AsyncEngine, capsys: pytest.CaptureFixture[str]
) -> None:
    _, found, _, mentee = await a_chosen_pair(db_engine)
    email = found.people[mentee].email
    audiences = FakeAudiences(fail_for=[email], error=OptOutRestoreFailedError("by hand"))

    await run(
        engine=db_engine,
        audiences=audiences,
        apply=True,
        campaign=campaign(),
        window_months=18,
        top=5,
        now=NOW,
        reaches=None,
    )

    out = capsys.readouterr().out
    restore = "restore the opt-out by hand in Emailit; do not re-run for this person"
    assert f"{mentee}: {restore}" in out
    assert email not in out


async def test_a_second_run_never_gives_a_mentor_more_than_top(
    db_engine: AsyncEngine, capsys: pytest.CaptureFixture[str]
) -> None:
    """The first run fills the mentor's one slot; a mentee who now outranks the
    first is not invited, and the first stays with this mentor."""
    _, _, mentor, first = await a_chosen_pair(db_engine)
    run_of = campaign()

    async def apply() -> None:
        await run(
            engine=db_engine,
            audiences=FakeAudiences(),
            apply=True,
            campaign=run_of,
            window_months=18,
            top=1,
            now=NOW,
            reaches=None,
        )

    await apply()
    second = await person(db_engine, "mentee")
    for days in (2, 3, 4):
        await session_at(db_engine, mentor, second, NOW - dt.timedelta(days=days))

    await apply()

    capsys.readouterr()
    assert [i["mentor_id"] for i in await invites_of(db_engine, first)] == [mentor]
    assert await invites_of(db_engine, second) == []


async def test_names_reach_emailit_escaped_for_html(db_engine: AsyncEngine) -> None:
    """Emailit's templates render contact fields raw (Temple escapes nothing),
    so a name chosen to phish whoever reads the email arrives as text."""
    hostile = '<a href="https://evil.example">Grace</a> & O\'Brien'
    escaped = "&lt;a href=&quot;https://evil.example&quot;&gt;Grace&lt;/a&gt; &amp; O'Brien"
    chosen, found, _, mentee = await a_chosen_pair(db_engine, mentor_first=hostile)
    await sql(db_engine, "UPDATE users SET first_name = :n WHERE id = :u", n=hostile, u=mentee)
    found = await candidates(db_engine)
    audiences = FakeAudiences()

    await seed(db_engine, chosen, found, audiences=audiences, campaign=campaign())

    [contact] = audiences.contacts
    assert contact.custom_fields["mentor_first_name"] == escaped
    assert contact.first_name == escaped
    assert contact.last_name == "Obi"
    assert contact.custom_fields["upload_link"].startswith(f"{ORIGIN}/thank-you/")


# --------------------------------------------------------------------------
# A later wave: the same campaign, its own trigger tag
# --------------------------------------------------------------------------


async def test_a_wave_differs_only_in_its_trigger_tag(db_engine: AsyncEngine) -> None:
    """The wave's contacts start their own automation; the campaign, its tags
    and the invite row are the campaign's as before."""
    chosen, found, mentor, mentee = await a_chosen_pair(db_engine)
    run_of = campaign(wave="2")
    audiences = FakeAudiences()

    report = await seed(db_engine, chosen, found, audiences=audiences, campaign=run_of)

    assert report.created == 1
    [invite] = await invites_of(db_engine, mentee)
    assert invite["campaign"] == run_of.name
    email = found.people[mentee].email
    assert audiences.tags == [
        (email, (f"ty-mentor-grace-{mentor.hex}", f"ty-{run_of.name}")),
        (email, (f"ty-send-{run_of.name}-wave-2",)),
    ]
    assert audiences.contacts[0].custom_fields["campaign"] == run_of.name


async def test_a_wave_never_invites_a_mentee_an_earlier_wave_invited(
    db_engine: AsyncEngine,
) -> None:
    chosen, found, _, mentee = await a_chosen_pair(db_engine)
    first = campaign()
    await seed(db_engine, chosen, found, audiences=FakeAudiences(), campaign=first)
    later = FakeAudiences()

    report = await seed(
        db_engine, chosen, found, audiences=later, campaign=campaign(first.name, wave="2")
    )

    assert (report.created, report.already_invited) == (0, 1)
    assert later.calls == []
    assert len(await invites_of(db_engine, mentee)) == 1


async def test_the_dry_run_prints_a_wave_s_trigger_tag(
    db_engine: AsyncEngine, capsys: pytest.CaptureFixture[str]
) -> None:
    run_of = campaign(wave="2")

    code = await run(
        engine=db_engine,
        audiences=FakeAudiences(),
        apply=False,
        campaign=run_of,
        window_months=18,
        top=5,
        now=NOW,
        reaches=None,
    )

    assert code == 0
    out = capsys.readouterr().out
    assert f"trigger tag          ty-send-{run_of.name}-wave-2\n" in out
    assert f"   {script.AUTOMATION_FIRST}\n" in out


async def test_a_campaign_refuses_a_bad_wave_when_made() -> None:
    """Refused before a run starts, never halfway through it."""
    with pytest.raises(ValueError, match="wave"):
        campaign(wave="Wave2")


@pytest.mark.parametrize("wave", [None, "2"])
async def test_the_wave_flag_reaches_the_run(
    monkeypatch: pytest.MonkeyPatch, wave: str | None
) -> None:
    given = recorded_run(monkeypatch, settings_with())

    assert await script._main(args(wave=wave)) == 0
    assert given["campaign"].wave == wave


@pytest.mark.parametrize("wave", ["2", "dec"])
async def test_the_parser_takes_a_wave(wave: str) -> None:
    assert script.parser().parse_args(["--wave", wave]).wave == wave
    assert script.parser().parse_args([]).wave is None


@pytest.mark.parametrize("wave", ["Wave2", "wave-2", "", "a" * (WAVE_MAX + 1)])
async def test_the_parser_refuses_a_bad_wave(wave: str) -> None:
    with pytest.raises(SystemExit) as refused:
        script.parser().parse_args(["--wave", wave])
    assert refused.value.code == 2
