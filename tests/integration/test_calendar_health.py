"""Finding a calendar grant that died without anybody looking.

**ADR 0004 names this gap in its own Confirmation section** — *"nothing
currently alerts when connected accounts are revoked. That is precisely how this
situation went unnoticed."* A grant revoked in Google's settings sends us
nothing, so the only way to find out is to ask.

Reactive detection already existed: a free/busy read that trips over a dead
grant records it. But that needs somebody to render that mentor's slots, so a
mentor nobody browses is a mentor whose calendar quietly stops being consulted.
That is what these cover.

**The negative cases carry the weight.** A sweep that marks connections dead is
easy; one that leaves a rate-limited mentor alone, and tells each mentor exactly
once no matter how often it runs, is the part that goes wrong.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from tests.deadlines import with_one_row_left
from tests.integration.factories import make_public_mentor
from tests.integration.helpers.runtime_jobs import jobs_on
from tests.off_the_loop import guarded

from app.domain.availability import UtcInterval
from app.infra.clients.meetings import CalendarAccessRevokedError, VenueUnavailableError
from app.infra.clients.secrets import seal
from app.infra.db.calendar_store import (
    CHECKS_PER_RUN,
    STALE_AFTER,
    check_connections,
    connections_due,
    record_failure,
)
from app.infra.jobs import runner
from app.infra.jobs.runner import SETTLE_SESSIONS_BUDGET, RuntimeJobs
from app.infra.pacing import ROW_ALLOWANCE_SECONDS, Deadline

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

KEY = Fernet.generate_key().decode()
NOW = dt.datetime(2026, 9, 1, 12, 0, tzinfo=dt.UTC)


class FakeGoogle:
    """Answers the probe, and records how many it was asked. ``when`` picks the
    calls that raise, by their number (from 1) and token; by default all."""

    def __init__(
        self,
        raises: Exception | None = None,
        *,
        when: Callable[[int, str], bool] = lambda _number, _token: True,
    ) -> None:
        self.raises = raises
        self.when = when
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> tuple[UtcInterval, ...]:
        self.calls.append(kwargs)
        if self.raises is not None and self.when(len(self.calls), kwargs["refresh_token"]):
            raise self.raises
        return ()


async def sweep(engine: AsyncEngine, google: FakeGoogle, **kwargs: Any) -> dict[str, int]:
    """One sweep in a session of its own. **Nothing commits here**: the sweep
    saves each mentor itself."""
    async with AsyncSession(engine) as session:
        counts = await check_connections(
            session,
            now=kwargs.pop("now", NOW),
            # Guarded (#370): the sweep must call Google off the event loop.
            reader=guarded("calendar health reader", google),
            client_id="cid",
            client_secret="secret",  # noqa: S106
            key=KEY,
            **kwargs,
        )
    return counts


async def a_connected_mentor(
    engine: AsyncEngine,
    tag: str,
    *,
    last_synced_at: dt.datetime | None = None,
    token: str = "a-refresh-token",  # noqa: S107
) -> UUID:
    """`token` is how a test tells one mentor's probe from another's."""
    mentor = await make_public_mentor(engine, tag)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO calendar_connections "
                "(user_id, provider, refresh_token_encrypted, status, last_synced_at) "
                "VALUES (:u, 'google', :t, 'active', :s)"
            ),
            {"u": mentor, "t": seal(token, key=KEY), "s": last_synced_at},
        )
    return mentor


async def connection(engine: AsyncEngine, mentor: UUID) -> dict[str, Any]:
    async with engine.begin() as conn:
        return dict(
            (
                await conn.execute(
                    text(
                        "SELECT status, last_error, last_synced_at, refresh_token_encrypted "
                        "FROM calendar_connections WHERE user_id = :u"
                    ),
                    {"u": mentor},
                )
            )
            .mappings()
            .one()
        )


async def queued(engine: AsyncEngine, mentor: UUID) -> list[str]:
    async with engine.begin() as conn:
        return [
            str(row)
            for row in (
                await conn.execute(
                    text(
                        "SELECT event_type FROM outbox_events WHERE payload ->> 'recipient_id' = :u"
                    ),
                    {"u": str(mentor)},
                )
            ).scalars()
        ]


# --------------------------------------------------------------------------
# Finding a dead grant
# --------------------------------------------------------------------------


async def test_a_revoked_grant_is_found_without_anybody_browsing(
    db_engine: AsyncEngine,
) -> None:
    """The whole point: no page view required."""
    mentor = await a_connected_mentor(db_engine, "health-dead")
    google = FakeGoogle(raises=CalendarAccessRevokedError("the grant was revoked"))

    counts = await sweep(db_engine, google)

    assert counts["disconnected"] == 1
    row = await connection(db_engine, mentor)
    assert row["status"] == "error"
    assert "revoked" in row["last_error"]
    # A grant Google has rejected is no longer a credential.
    assert row["refresh_token_encrypted"] == ""


async def test_the_mentor_is_told(
    db_engine: AsyncEngine,
) -> None:
    """Detecting it and saying nothing would leave the gap exactly where it was."""
    mentor = await a_connected_mentor(db_engine, "health-told")
    await sweep(db_engine, FakeGoogle(raises=CalendarAccessRevokedError("revoked")))

    assert await queued(db_engine, mentor) == ["calendar_disconnected"]


async def test_a_second_sweep_does_not_tell_them_again(
    db_engine: AsyncEngine,
) -> None:
    """**The bug this shape forecloses.** The sweep runs hourly.

    `record_failure` only matches an `active` row, so the second attempt writes
    nothing and enqueues nothing — and the connection is no longer `active`, so
    it is not even selected. Both guards are asserted because either alone would
    look like it worked.
    """
    mentor = await a_connected_mentor(db_engine, "health-once")
    google = FakeGoogle(raises=CalendarAccessRevokedError("revoked"))
    await sweep(db_engine, google)

    second = await sweep(db_engine, google)

    assert second["checked"] == 0
    assert len(google.calls) == 1
    assert await queued(db_engine, mentor) == ["calendar_disconnected"]


async def test_recording_the_same_death_twice_tells_them_once(
    db_engine: AsyncEngine,
) -> None:
    """**`record_failure`'s own guard, asserted at its own level.**

    The sweep never calls it twice — a dead connection is no longer `active`, so
    it is not selected again — which means the test above passes with the guard
    removed. It proves the *selection*, not the guard.

    The guard still matters, for the path the sweep is not: two slot renders for
    the same mentor can both read a live token, both hear `invalid_grant`, and
    both record it. The first moves the row; the second matches nothing and must
    stay silent rather than sending a duplicate.
    """
    mentor = await a_connected_mentor(db_engine, "health-twice")

    async with AsyncSession(db_engine) as session:
        first = await record_failure(session, mentor, "revoked")
        second = await record_failure(session, mentor, "revoked again")
        await session.commit()

    assert (first, second) == (True, False)
    assert await queued(db_engine, mentor) == ["calendar_disconnected"]
    # The first message wins: the second call found nothing to change, so it did
    # not overwrite the reason either.
    assert (await connection(db_engine, mentor))["last_error"] == "revoked"


# --------------------------------------------------------------------------
# Leaving a working one alone
# --------------------------------------------------------------------------


async def test_a_healthy_grant_is_stamped_and_then_skipped(
    db_engine: AsyncEngine,
) -> None:
    """`last_synced_at` had no writer at all before this — the API described it
    as "when the platform last read your busy hours" and it was null forever."""
    mentor = await a_connected_mentor(db_engine, "health-ok")
    google = FakeGoogle()

    first = await sweep(db_engine, google)
    second = await sweep(db_engine, google)

    assert first["healthy"] == 1
    assert (await connection(db_engine, mentor))["last_synced_at"] == NOW
    assert second["checked"] == 0, "a connection confirmed minutes ago is not re-probed"
    assert len(google.calls) == 1


async def test_a_stale_grant_is_probed_again(
    db_engine: AsyncEngine,
) -> None:
    """Otherwise one success would trust a connection forever."""
    await a_connected_mentor(db_engine, "health-stale", last_synced_at=NOW - dt.timedelta(days=2))
    google = FakeGoogle()

    counts = await sweep(db_engine, google)

    assert counts["checked"] == 1
    assert counts["healthy"] == 1


async def test_grants_that_keep_failing_cannot_block_the_rest(
    db_engine: AsyncEngine,
) -> None:
    """**Drawn at random, not longest-waiting first.** A failed probe stamps
    nothing, so in any fixed order the same unreachable grants would fill every
    run's limit and the others would never be checked."""
    for tag in ("health-stuck-a", "health-stuck-b"):
        await a_connected_mentor(db_engine, tag, token="stuck")  # noqa: S106
    working = await a_connected_mentor(
        db_engine,
        "health-behind",
        last_synced_at=NOW - dt.timedelta(days=2),
        token="works",  # noqa: S106
    )

    google = FakeGoogle(
        raises=VenueUnavailableError("still down"),
        when=lambda _, token: token == "stuck",  # noqa: S105
    )
    for _ in range(60):  # a one in three draw misses 60 times about never
        await sweep(db_engine, google, limit=1)

    assert (await connection(db_engine, working))["last_synced_at"] == NOW


async def test_a_run_checks_no_more_than_its_limit(db_engine: AsyncEngine) -> None:
    for tag in ("health-limit-a", "health-limit-b", "health-limit-c"):
        await a_connected_mentor(db_engine, tag)
    google = FakeGoogle()

    counts = await sweep(db_engine, google, limit=2)

    assert (counts["checked"], len(google.calls)) == (2, 2)


async def test_no_check_starts_without_time_to_finish(db_engine: AsyncEngine) -> None:
    """The first starts with exactly one allowance left; by the second the
    clock has moved past it."""
    for tag in ("health-time-a", "health-time-b"):
        await a_connected_mentor(db_engine, tag)
    google = FakeGoogle()

    counts = await sweep(db_engine, google, deadline=with_one_row_left())

    assert (counts["checked"], len(google.calls)) == (1, 1)


async def test_each_check_is_saved_before_the_next_starts(db_engine: AsyncEngine) -> None:
    """A run cut off part way keeps what it found."""
    mentors = [await a_connected_mentor(db_engine, f"health-saved-{n}") for n in "ab"]

    dies = FakeGoogle(raises=RuntimeError("cut off"), when=lambda number, _: number == 2)

    with pytest.raises(RuntimeError):
        await sweep(db_engine, dies)

    stamped = [(await connection(db_engine, mentor))["last_synced_at"] for mentor in mentors]
    assert sorted(stamped, key=lambda when: when is None) == [NOW, None]


async def test_a_dry_run_saves_nothing(db_engine: AsyncEngine) -> None:
    mentor = await a_connected_mentor(db_engine, "health-dry")

    counts = await sweep(
        db_engine, FakeGoogle(raises=CalendarAccessRevokedError("revoked")), dry_run=True
    )

    assert counts["disconnected"] == 1
    assert (await connection(db_engine, mentor))["status"] == "active"
    assert await queued(db_engine, mentor) == []


async def test_a_connection_confirmed_moments_ago_is_not_due(
    db_engine: AsyncEngine,
) -> None:
    """The staleness filter is what stops this being a request per mentor per
    run forever. Asserted at the boundary rather than only well past it."""
    await a_connected_mentor(db_engine, "health-boundary", last_synced_at=NOW)
    google = FakeGoogle()

    counts = await sweep(db_engine, google, stale_after=dt.timedelta(hours=12))

    assert counts["checked"] == 0
    assert google.calls == []


# --------------------------------------------------------------------------
# A bad afternoon is not a dead grant
# --------------------------------------------------------------------------


async def test_an_unreachable_google_changes_nothing(
    db_engine: AsyncEngine,
) -> None:
    """**The failure that must not cost a mentor their connection.**

    Not marked, not stamped, not told. Leaving `last_synced_at` alone is what
    makes the next run try again — stamping it on a failed probe would treat an
    outage as twelve hours of confirmed health.
    """
    mentor = await a_connected_mentor(db_engine, "health-blip")

    counts = await sweep(db_engine, FakeGoogle(raises=VenueUnavailableError("429")))

    assert counts == {"checked": 1, "healthy": 0, "disconnected": 0, "unreachable": 1}
    row = await connection(db_engine, mentor)
    assert row["status"] == "active"
    assert row["last_synced_at"] is None
    assert await queued(db_engine, mentor) == []


async def test_one_unreachable_mentor_does_not_stop_the_sweep(
    db_engine: AsyncEngine,
) -> None:
    """A sweep that raised on the first bad grant would leave the rest unchecked
    for as long as it was down."""

    await a_connected_mentor(db_engine, "health-many-a")
    await a_connected_mentor(db_engine, "health-many-b")

    counts = await sweep(
        db_engine,
        FakeGoogle(raises=VenueUnavailableError("down"), when=lambda number, _: number == 1),
    )

    assert counts["checked"] == 2
    assert counts["unreachable"] == 1
    assert counts["healthy"] == 1


async def test_a_credential_that_cannot_be_opened_is_treated_as_dead(
    db_engine: AsyncEngine,
) -> None:
    """A rotated key. Retrying cannot fix it, and the mentor's fix is the same
    as for a revoked grant — so it is recorded the same way."""
    mentor = await make_public_mentor(db_engine, "health-badkey")
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO calendar_connections "
                "(user_id, provider, refresh_token_encrypted, status) "
                "VALUES (:u, 'google', :t, 'active')"
            ),
            {"u": mentor, "t": seal("token", key=Fernet.generate_key().decode())},
        )
    google = FakeGoogle()

    counts = await sweep(db_engine, google)

    assert counts["disconnected"] == 1
    assert google.calls == [], "a token we cannot open is never sent to Google"
    assert (await connection(db_engine, mentor))["status"] == "error"


# --------------------------------------------------------------------------
# What is not touched
# --------------------------------------------------------------------------


async def test_a_disconnected_mentor_is_not_probed(
    db_engine: AsyncEngine,
) -> None:
    """They asked us to stop. Probing anyway would be a request per sweep,
    forever, against a grant we were told to forget."""
    mentor = await a_connected_mentor(db_engine, "health-revoked")
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE calendar_connections SET status = 'revoked', "
                "refresh_token_encrypted = '' WHERE user_id = :u"
            ),
            {"u": mentor},
        )
    google = FakeGoogle()

    counts = await sweep(db_engine, google)

    assert counts["checked"] == 0
    assert google.calls == []


async def test_the_due_query_itself_returns_only_live_grants(
    db_engine: AsyncEngine,
) -> None:
    """**The filter at its own level.** The sweep looks up a token before
    calling anything, so a revoked row selected here would be dropped a step
    later and the test above would still pass — it proves the token lookup, not
    the query.

    The filter is what keeps this from being a pointless lookup per dead
    connection on every run, forever.
    """
    live = await a_connected_mentor(db_engine, "health-due-live")
    for tag, status in (("health-due-revoked", "revoked"), ("health-due-error", "error")):
        gone = await a_connected_mentor(db_engine, tag)
        async with db_engine.begin() as conn:
            await conn.execute(
                text("UPDATE calendar_connections SET status = :s WHERE user_id = :u"),
                {"s": status, "u": gone},
            )

    async with AsyncSession(db_engine) as session:
        due = await connections_due(session, now=NOW, stale_after=STALE_AFTER, limit=CHECKS_PER_RUN)

    assert due == (live,)


async def test_the_probe_asks_for_the_narrowest_window(
    db_engine: AsyncEngine,
) -> None:
    """The answer is not wanted — only whether the grant still works."""
    await a_connected_mentor(db_engine, "health-window")
    google = FakeGoogle()

    await sweep(db_engine, google)

    (call,) = google.calls
    assert call["start"] == NOW
    assert call["end"] - call["start"] == dt.timedelta(hours=1)


async def test_a_mentor_with_no_connection_is_never_reached(
    db_engine: AsyncEngine,
) -> None:
    """Most mentors, and they must cost nothing."""
    await make_public_mentor(db_engine, "health-none")
    google = FakeGoogle()

    counts = await sweep(db_engine, google)

    assert counts["checked"] == 0
    assert google.calls == []


# --------------------------------------------------------------------------
# Inside the hourly job
# --------------------------------------------------------------------------


@pytest.fixture
def job_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The settlement's own clock, in seconds, moved only by a test."""
    now = [0.0]
    monkeypatch.setattr(
        runner,
        "Deadline",
        SimpleNamespace(after=lambda budget: Deadline.after(budget, clock=lambda: now[0])),
    )
    monkeypatch.setattr(
        RuntimeJobs,
        "_calendar_health",
        lambda _self: {"client_id": "cid", "client_secret": "secret", "key": KEY},
    )
    return now


async def test_waiting_emails_go_out_when_every_calendar_check_times_out(
    db_engine: AsyncEngine,
    migrated_database: str,
    monkeypatch: pytest.MonkeyPatch,
    job_clock: list[float],
) -> None:
    """**Emails first, calendars last, and the job ends in time.** Every probe
    takes both its timeouts here, with more calendars due than fit."""
    waiting = await a_connected_mentor(db_engine, "health-job-told")
    async with AsyncSession(db_engine) as session:
        await record_failure(session, waiting, "revoked")
        await session.commit()
    for n in range(6):
        await a_connected_mentor(db_engine, f"health-job-{n}")
    order: list[str] = []

    class Notifier:
        def send(self, **_: Any) -> None:
            order.append("email")

    def times_out(**_: Any) -> tuple[UtcInterval, ...]:
        order.append("calendar")
        job_clock[0] += ROW_ALLOWANCE_SECONDS
        raise VenueUnavailableError("timed out")

    monkeypatch.setattr(runner, "notifier_for", lambda _s: Notifier())
    monkeypatch.setattr(runner, "free_busy", times_out)

    jobs = jobs_on(migrated_database)
    result = await jobs.run("settle-sessions")

    fits = int(SETTLE_SESSIONS_BUDGET.total_seconds() // ROW_ALLOWANCE_SECONDS)
    assert order == ["email"] + ["calendar"] * fits
    assert result.counts["messages"] == 1
    assert job_clock[0] <= SETTLE_SESSIONS_BUDGET.total_seconds()


@pytest.mark.usefixtures("db_engine")
async def test_every_send_step_is_given_the_job_s_own_deadline(
    migrated_database: str, monkeypatch: pytest.MonkeyPatch, job_clock: list[float]
) -> None:
    """One limit for the whole run, not one per step."""
    given: dict[str, Deadline] = {}

    def spy(step: str) -> Any:
        async def called(*_: Any, deadline: Deadline, **__: Any) -> dict[str, int]:
            given[step] = deadline
            return {}

        return called

    steps = ("drain", "drain_push", "drain_emailit_tags", "drain_analytics")
    for step in steps:
        monkeypatch.setattr(runner, step, spy(step))
    for adapter in ("live_web_push", "sending", "live_analytics_sink"):
        monkeypatch.setattr(runner, adapter, lambda _: object())

    jobs = jobs_on(migrated_database)
    await jobs.run("settle-sessions")

    assert set(given) == set(steps)
    job_clock[0] = SETTLE_SESSIONS_BUDGET.total_seconds() - 1
    assert {step for step, deadline in given.items() if deadline.allows()} == set(steps)
    job_clock[0] += 1
    assert not any(deadline.allows() for deadline in given.values())


@pytest.mark.usefixtures("job_clock")
async def test_a_dry_run_of_the_job_changes_no_connection(
    db_engine: AsyncEngine,
    migrated_database: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mentor = await a_connected_mentor(db_engine, "health-job-dry")

    def revoked(**_: Any) -> tuple[UtcInterval, ...]:
        raise CalendarAccessRevokedError("revoked")

    monkeypatch.setattr(runner, "free_busy", revoked)

    jobs = jobs_on(migrated_database)
    result = await jobs.run("settle-sessions", dry_run=True)

    assert result.counts["disconnected_calendars"] == 1
    assert (await connection(db_engine, mentor))["status"] == "active"
