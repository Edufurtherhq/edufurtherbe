"""One dispatcher for recurring runtime work, independent of its trigger."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.config import Settings, get_settings, member_sync_gaps
from app.core.errors import ConfigurationError, ValidationError
from app.domain.activity import activity_day
from app.domain.availability import booking_window
from app.domain.credits import credit_ladder
from app.domain.institutions import CatalogueError, CatalogueRow, to_catalogue_row
from app.domain.member_sync import MemberAudiences
from app.infra.auth.admin import auth_admin_for
from app.infra.clients.emailit_audiences import (
    AudiencesPort,
    NullAudiences,
    audiences_for,
    sending,
)
from app.infra.clients.hipolabs import FileCatalogue, HipolabsCatalogue
from app.infra.clients.loops_contacts import loops_contacts_for
from app.infra.clients.meetings import (
    CalendarPort,
    NullCalendar,
    NullRooms,
    RoomsPort,
    calendar_for,
    free_busy,
    rooms_for,
)
from app.infra.clients.notifications import EmailNotifier, NullNotifier, notifier_for
from app.infra.clients.posthog import live_analytics_sink
from app.infra.clients.posthog_admin import PostHogAdmin, posthog_admin_for
from app.infra.clients.scheduler import NullScheduler, scheduler_for
from app.infra.clients.video_host import video_host_for
from app.infra.clients.web_push import live_web_push
from app.infra.db.account_purge import purge_counts, purge_due_accounts
from app.infra.db.calendar_store import check_connections, free_busy_reader
from app.infra.db.credit_expiry import expirable_credit_count, expire_credits
from app.infra.db.credit_grants import grant_monthly_credits, owed_count
from app.infra.db.credit_reminders import (
    CREDIT_REMINDERS,
    expiring_soon,
    remind_about_expiring_credits,
)
from app.infra.db.engine import create_session_factory, database_engine
from app.infra.db.idempotency import sweep_expired_keys
from app.infra.db.intake_file_store import sweep_counts, sweep_intake_files
from app.infra.db.member_sync import member_audiences, reconcile_members
from app.infra.db.mentor_status_store import remind_returning_mentors
from app.infra.db.message_file_store import message_sweep_counts, sweep_message_files
from app.infra.db.next_available_store import refresh_next_available
from app.infra.db.outbox import (
    drain,
    drain_analytics,
    drain_emailit_tags,
    drain_member_sync,
    drain_push,
)
from app.infra.db.session_setups import drain_setups
from app.infra.db.session_type_store import finalise_scheduled_deletions
from app.infra.db.session_writer import (
    confirm_presence,
    expire_requests,
    follow_ups_for,
    measure_minutes,
    remind_unreviewed,
    retry_releases,
    set_up_session,
    settle_attendance,
)
from app.infra.db.session_writer.attendance import RECORDS_READ_BUDGET
from app.infra.db.site_requests import sweep_site_requests
from app.infra.db.triggers import timestamps_from_source_across
from app.infra.db.visitor_day_keys import prune_past_keys
from app.infra.etl.institutions import country_ids, link_education, mirror
from app.infra.jobs.manifest import RUNTIME_JOB_NAMES
from app.infra.pacing import Deadline
from app.infra.posthog_dashboards.run import Plan, sync_dashboards
from app.infra.posthog_dashboards.sync import NOT_WORK as DASHBOARD_NOT_WORK
from app.infra.storage.supabase import image_storage_for, intake_storage_for

logger = logging.getLogger(__name__)
INSTITUTION_TABLES = ("institutions", "education_entries")
CATALOGUE_TIMEOUT = httpx.Timeout(60.0, connect=15.0)

#: How long QStash waits on one `settle-sessions` delivery: the run paces
#: every send, release and check against it (#423). A copy of the manifest's `timeout`,
#: because the service may run without `config/`;
#: `test_runtime_schedules` fails when the two diverge.
SETTLE_SESSIONS_BUDGET = dt.timedelta(seconds=120)
#: What `sync-emailit-members` may spend: under its 120s QStash timeout, with
#: room for the member in flight when it runs out.
MEMBER_SYNC_BUDGET = dt.timedelta(seconds=90)


def retention_counts(
    files: dict[str, int], *, idempotency_keys: int, visitor_day_keys: int, site_requests: int
) -> dict[str, int]:
    """What the daily retention job reports — the one place its keys are named.

    The file steps' keys come from `sweep_counts` and `message_sweep_counts`;
    this adds the two key sweeps' and the public forms'. In a dry run each is
    what *would* be removed.
    """
    return {
        **files,
        "idempotency_keys_deleted": idempotency_keys,
        "visitor_day_keys_deleted": visitor_day_keys,
        "site_requests_deleted": site_requests,
    }


#: Per job, the counts that describe a run rather than count work done: a
#: run with only these is a no-op.
NOT_WORK: dict[str, frozenset[str]] = {
    "sync-posthog-dashboards": DASHBOARD_NOT_WORK,
    # Members read and strangers listed are not work; only who drifted is.
    "reconcile-emailit-members": frozenset({"members", "unknown"}),
}


class UnknownRuntimeJobError(ValueError):
    """A trigger named no runtime job declared by this application."""


@dataclass(frozen=True, slots=True)
class JobResult:
    """Machine-readable outcome; no-op is a successful terminal state."""

    name: str
    job_id: str | None
    status: str
    counts: dict[str, int] = field(default_factory=dict)


class RuntimeJobs:
    """Dispatch every supported job through one reusable surface."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        engine: AsyncEngine | None = None,
        institution_file: Path | None = None,
        reporter: Callable[[str], None] | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._shared_engine = engine
        self.institution_file = institution_file
        self.report = reporter or (lambda _message: None)

    def _engine(self) -> AbstractAsyncContextManager[AsyncEngine]:
        """The engine this run uses: the service's shared one, left open, or for
        the command line one of its own, closed after the run."""
        if self._shared_engine is not None:
            return nullcontext(self._shared_engine)
        return database_engine(self.settings)

    async def run(
        self,
        name: str,
        *,
        job_id: str | None = None,
        dry_run: bool = False,
        message_id: str | None = None,
    ) -> JobResult:
        if name not in RUNTIME_JOB_NAMES:
            raise UnknownRuntimeJobError(name)
        return await self._run_named(name, job_id=job_id, dry_run=dry_run, message_id=message_id)

    async def _run_named(
        self,
        name: str,
        *,
        job_id: str | None,
        dry_run: bool,
        message_id: str | None,
    ) -> JobResult:
        logger.info(
            "runtime job started",
            extra={"job_name": name, "job_id": job_id, "upstash_message_id": message_id},
        )
        methods = {
            "settle-sessions": self._settle_sessions,
            "credit-reminders": self._credit_reminders,
            "monthly-credits": self._monthly_credits,
            "expire-credits": self._expire_credits,
            "sync-institutions": self._sync_institutions,
            "refresh-next-available": self._refresh_next_available,
            "sweep-intake-files": self._sweep_intake_files,
            "purge-deleted-users": self._purge_deleted_users,
            "sync-posthog-dashboards": self._sync_posthog_dashboards,
            "reconcile-emailit-members": self._reconcile_emailit_members,
            "sync-emailit-members": self._sync_emailit_members,
        }
        counts = await methods[name](dry_run=dry_run)
        described = NOT_WORK.get(name, frozenset())
        did = any(value for key, value in counts.items() if key not in described)
        status = "completed" if did else "no-op"
        logger.info(
            "runtime job finished",
            extra={
                "job_name": name,
                "job_id": job_id,
                "upstash_message_id": message_id,
                "job_status": status,
                "job_counts": counts,
            },
        )
        return JobResult(name=name, job_id=job_id, status=status, counts=counts)

    def _live_in_production(self, adapter: Any, null: type, setting: str) -> Any:
        """The adapter, unless production would run on a null one.

        **A job in production never runs on a null adapter.** The web app cannot
        start that way (`production_gaps`), but a recovery script builds its own
        settings, and on a null notifier `drain` marks every pending message
        sent: real users' emails, lost with nothing to retry them.
        """
        if self.settings.environment == "production" and isinstance(adapter, null):
            raise ConfigurationError(
                f"{setting} is not set: refusing to run a production job that would "
                "silently drop what it should send or clean up"
            )
        return adapter

    def _notifier(self) -> EmailNotifier | NullNotifier:
        notifier: EmailNotifier | NullNotifier = self._live_in_production(
            notifier_for(self.settings), NullNotifier, "LOOPS_API_KEY"
        )
        return notifier

    def _audiences(self) -> AudiencesPort:
        audiences: AudiencesPort = self._live_in_production(
            audiences_for(self.settings), NullAudiences, "EMAILIT_API_KEY"
        )
        return audiences

    def _member_audiences(self) -> MemberAudiences | None:
        """This environment's member audiences, or ``None`` while the sync is
        off. On but unready is logged and skipped: the web app refuses to start
        that way (`member_sync_gaps`), so only a script meets it."""
        targets = member_audiences(self.settings)
        if targets is None and self.settings.emailit_member_sync_enabled:
            logger.warning(
                "emailit member sync skipped: %s", "; ".join(member_sync_gaps(self.settings))
            )
        return targets

    def _calendar(self) -> CalendarPort:
        calendar: CalendarPort = self._live_in_production(
            calendar_for(self.settings),
            NullCalendar,
            "GOOGLE_OAUTH_CLIENT_ID, GOOGLE_OAUTH_CLIENT_SECRET or GOOGLE_CALENDAR_REFRESH_TOKEN",
        )
        return calendar

    def _rooms(self) -> RoomsPort:
        """Daily's client for the meeting records, or none when unconfigured."""
        rooms: RoomsPort = self._live_in_production(
            rooms_for(self.settings), NullRooms, "DAILY_API_KEY"
        )
        return rooms

    def _calendar_health(self) -> dict[str, str] | None:
        settings = self.settings
        if not (
            settings.google_calendar_client_id
            and settings.google_calendar_client_secret
            and settings.calendar_token_key
        ):
            return None
        return {
            "client_id": settings.google_calendar_client_id,
            "client_secret": settings.google_calendar_client_secret.get_secret_value(),
            "key": settings.calendar_token_key.get_secret_value(),
        }

    async def _settle_sessions(self, *, dry_run: bool) -> dict[str, int]:
        deadline = Deadline.after(SETTLE_SESSIONS_BUDGET)
        async with self._engine() as engine, AsyncSession(engine) as session:
            now = dt.datetime.now(dt.UTC)
            # The database's clock at the run's first transaction: every
            # row this run writes gets an `updated_at` at or after it.
            run_started = (await session.execute(select(func.now()))).scalar_one()
            calendar = self._calendar()
            # **A dry run deletes nothing in Google**: rolling back the
            # database does not unsend the cancellation Google emails.
            expired = await expire_requests(
                session, now=now, calendar=NullCalendar() if dry_run else calendar
            )
            # Presence first (#382): a party no webhook reported is read
            # from Daily's records, and a session those cannot be read for
            # waits rather than settling on silence.
            records = Deadline.after(RECORDS_READ_BUDGET)
            rooms = self._rooms()
            check = await confirm_presence(session, now=now, rooms=rooms, deadline=records)
            settled = await settle_attendance(
                session,
                now=now,
                ladder=credit_ladder(self.settings),
                settings=self.settings,
                unverified=check.waiting,
                unread=check.unread,
            )
            # After attendance, so a session that ended this hour no longer
            # holds its scheduled offering open (#218).
            finalised = await finalise_scheduled_deletions(session)
            nudged = await remind_unreviewed(session, now=now)
            # Before the drain, so the reminder goes out in this same run.
            returning = await remind_returning_mentors(session, now=now)
            # **Attendance is committed before the slower steps** (Codex on
            # #393). Everything below is serial network calls under one 120s
            # limit; if one runs the job out, the outcomes and refunds
            # decided above must not roll back with it. Each phase above is
            # idempotent, so a retry after this point repeats nothing.
            if not dry_run:
                await session.commit()
            # Measured minutes after attendance is committed, and inside
            # what is left of the **one** records budget, so the job's limit
            # still holds with both reads (Integrations PRD, decision 4).
            # **Its own error boundary**: a stats refinement must never stop
            # the drain and the releases below from running. A savepoint
            # undoes only this phase: a dry run has committed nothing yet,
            # and a session rollback would discard what it settled and queued.
            try:
                async with session.begin_nested():
                    measured = await measure_minutes(
                        session, now=now, rooms=rooms, deadline=records
                    )
                if not dry_run:
                    await session.commit()
            except Exception:
                logger.exception("measuring minutes failed; the settlement run goes on")
                # A real run committed everything before this phase, so
                # a rollback loses only the minutes; a dry run keeps its
                # pending writes for the drain to count.
                if not dry_run:
                    await session.rollback()
                measured = 0
            # **Commit what was queued before anything is sent.** If the run
            # died after the provider accepted a message but before one final
            # commit, the claims and outbox rows would roll back and the
            # retried run would queue and send them again under a new
            # idempotency key. Committed first, a failed drain leaves them
            # pending for the next run instead.
            if not dry_run:
                await session.commit()
            sent = await drain(
                session,
                notifier=NullNotifier() if dry_run else self._notifier(),
                now=now,
                deadline=deadline,
            )
            # Pushes a request did not send (decision 312); a dry run
            # pushes nothing, and with push off they wait.
            web_push = None if dry_run else live_web_push(self.settings)
            pushed = (
                {}
                if web_push is None
                else await drain_push(session, web_push=web_push, now=now, deadline=deadline)
            )
            # Email and push marks are committed before the tags and the
            # analytics, so a failure in either cannot roll them back and
            # resend them.
            if not dry_run:
                await session.commit()
            # Sessions a request saved but could not finish setting up
            # (decision 401): the room, invite and reminders, committed each.
            # Before the tags and the analytics, since two people are waiting.
            set_up = partial(
                set_up_session,
                follow_ups=follow_ups_for(
                    self.settings,
                    rooms=rooms,
                    calendar=calendar,
                    scheduler=self._live_in_production(
                        scheduler_for(self.settings), NullScheduler, "QSTASH_TOKEN"
                    ),
                ),
            )
            setups = (
                {} if dry_run else await drain_setups(session, set_up=set_up, deadline=deadline)
            )
            # Contact tags a request did not add (decision 372); a dry run
            # adds none, and with Emailit off they wait.
            audiences = None if dry_run else sending(audiences_for(self.settings))
            tagged = (
                {}
                if audiences is None
                else await drain_emailit_tags(
                    session, audiences=audiences, now=now, deadline=deadline
                )
            )
            if not dry_run:
                await session.commit()
            # Analytics events (PRD 30); a dry run sends none, and with
            # analytics off they wait.
            sink = None if dry_run else live_analytics_sink(self.settings)
            tracked = (
                {}
                if sink is None
                else await drain_analytics(session, sink=sink, now=now, deadline=deadline)
            )
            if not dry_run:
                await session.commit()
            if dry_run:
                await session.rollback()
            else:
                await session.commit()
            # After everything above is committed: Google round trips,
            # bounded, paced and committed per row (#423). A dry run only
            # counts.
            released = await retry_releases(
                session,
                now=now,
                calendar=calendar,
                deadline=deadline,
                untouched_since=run_started,
                dry_run=dry_run,
            )
            # **Mentors' calendars last**: nobody waits on a check, so a slow
            # Google costs only checks, never a message or a release above. The
            # email telling a mentor their calendar stopped goes out with the
            # next run.
            oauth = self._calendar_health()
            health = (
                {"disconnected": 0}
                if oauth is None
                else await check_connections(
                    session,
                    now=now,
                    reader=free_busy,
                    client_id=oauth["client_id"],
                    client_secret=oauth["client_secret"],
                    key=oauth["key"],
                    deadline=deadline,
                    dry_run=dry_run,
                )
            )
            if dry_run:
                await session.rollback()
            return {
                "expired_requests": expired,
                "settled_sessions": settled,
                "measured_sessions": measured,
                "deleted_session_types": finalised,
                "review_nudges": nudged,
                "return_reminders": returning,
                "disconnected_calendars": health["disconnected"],
                "messages": sum(sent.values()),
                # Pushes taken, and refused by every browser (decision 312).
                "pushes_sent": pushed.get("sent", 0),
                "pushes_failed": pushed.get("failed", 0),
                "sessions_set_up": setups.get("sent", 0),
                "setups_failed": setups.get("failed", 0),
                "tags_sent": tagged.get("sent", 0),
                "tags_failed": tagged.get("failed", 0),
                "analytics_sent": tracked.get("sent", 0),
                "analytics_failed": tracked.get("failed", 0),
                "released_calendar_events": released,
            }

    async def _refresh_next_available(self, *, dry_run: bool) -> dict[str, int]:
        async with self._engine() as engine:
            factory = create_session_factory(engine)
            async with factory() as session:
                # Commits per mentor itself (see its docstring), so a run that
                # times out keeps what it finished; a dry run writes nothing.
                return await refresh_next_available(
                    session,
                    max_age=dt.timedelta(minutes=self.settings.next_available_max_age_minutes),
                    window=booking_window(self.settings),
                    # No factory on a dry run: the reader then records a dead
                    # grant in this session, which the dry run rolls back.
                    reader=free_busy_reader(
                        self.settings, None if dry_run else factory, fail_open=False
                    ),
                    dry_run=dry_run,
                )

    async def _sweep_intake_files(self, *, dry_run: bool) -> dict[str, int]:
        """The daily retention job: intake files, message files never sent
        (decision 302), expired idempotency keys, past visitor day keys, and the
        public site's forms past their time (decision 397).

        The last three (#353, decision 348) ride here rather than on schedules
        of their own, because every step exists for one reason — not keeping
        what could tie data to a person past its use — and another schedule
        would be one more thing to set up on every environment. Visits delete
        past day keys too; this run catches a day nobody visited after. All
        three run even with no storage configured.
        """
        settings = self.settings
        now = dt.datetime.now(dt.UTC)
        async with self._engine() as engine:
            factory = create_session_factory(engine)
            async with factory() as session:
                keys = await sweep_expired_keys(session, now=now, dry_run=dry_run)
            async with factory() as session:
                day_keys = await prune_past_keys(session, today=activity_day(now), dry_run=dry_run)
                await session.commit()
            async with factory() as session:
                forms = await sweep_site_requests(session, now=now, dry_run=dry_run)
                await session.commit()
            with httpx.Client(timeout=CATALOGUE_TIMEOUT) as client:
                storage = intake_storage_for(settings, client)
                if storage is None:
                    # No bucket means uploads are refused, so there are no files
                    # to sweep; a no-op rather than a failure QStash would retry.
                    logger.warning("intake file sweep skipped: intake storage is not configured")
                    files = sweep_counts() | message_sweep_counts()
                else:
                    async with factory() as session:
                        files = await sweep_intake_files(
                            session,
                            storage,
                            now=now,
                            retention_days=settings.intake_file_retention_days,
                            unused_hours=settings.intake_file_unused_hours,
                            dry_run=dry_run,
                        )
                    # The same bucket and the same unused-hours setting.
                    async with factory() as session:
                        files |= await sweep_message_files(
                            session,
                            storage,
                            now=now,
                            unused_hours=settings.intake_file_unused_hours,
                            dry_run=dry_run,
                        )
            return retention_counts(
                files, idempotency_keys=keys, visitor_day_keys=day_keys, site_requests=forms
            )

    async def _purge_deleted_users(self, *, dry_run: bool) -> dict[str, int]:
        """Purge self-deleted accounts past their 30 days (`account_purge`).

        **Never without Supabase**: purging our row while Supabase keeps the
        sign-in would orphan it, so an unconfigured run purges nothing and says
        so. The image bucket rides on the same two settings. Without a Loops or
        Emailit key that contact is kept, which only an unconfigured local run meets.
        Without Mux, an account whose invites hold a clip is deferred (none can).
        """
        with httpx.Client(timeout=CATALOGUE_TIMEOUT) as client:
            admin = auth_admin_for(self.settings)
            storage = image_storage_for(self.settings, client)
            if admin is None or storage is None:
                logger.warning("account purge skipped: Supabase is not configured")
                return purge_counts()
            async with self._engine() as engine:
                return await purge_due_accounts(
                    create_session_factory(engine),
                    admin=admin,
                    contacts=loops_contacts_for(self.settings),
                    audiences=audiences_for(self.settings),
                    video_host=video_host_for(self.settings),
                    storage=storage,
                    analytics=live_analytics_sink(self.settings),
                    now=dt.datetime.now(dt.UTC),
                    dry_run=dry_run,
                )

    async def _sync_posthog_dashboards(self, *, dry_run: bool) -> dict[str, int]:
        """Make the managed PostHog dashboards match the repo, so every insight
        lists the internal accounts as they are today (decision 344).
        **Skipped, not failed, without the private API outside production**:
        analytics is optional until configured, and a refusal would only make
        QStash retry it. In production, where the job is on only once someone
        enabled it, a missing setting fails the run. One run at a time: a run
        that finds the lock held does nothing."""
        try:
            admin: PostHogAdmin | None = posthog_admin_for(self.settings)
        except ConfigurationError:
            admin = None
        admin = self._live_in_production(
            admin, type(None), "ANALYTICS_API_HOST, ANALYTICS_PROJECT_ID or ANALYTICS_API_KEY"
        )
        if admin is None:
            logger.warning("PostHog dashboard sync skipped: the analytics API is not configured")
            return Plan().counts()
        async with self._engine() as engine:
            plan = await sync_dashboards(create_session_factory(engine), admin, apply=not dry_run)
        if plan is None:
            logger.info("another PostHog dashboard sync is running; this run did nothing")
            return Plan().counts()
        return plan.counts()

    async def _sync_emailit_members(self, *, dry_run: bool) -> dict[str, int]:
        """Send the queued Emailit member syncs (decision 377). **Its own job**,
        on its own budget, so an Emailit outage never eats settlement's. A dry
        run sends none, and with the sync off they wait."""
        targets = None if dry_run else self._member_audiences()
        if targets is None:
            return {"members_synced": 0, "members_failed": 0}
        deadline = Deadline.after(MEMBER_SYNC_BUDGET)
        async with (
            self._engine() as engine,
            create_session_factory(engine)() as session,
        ):
            counts = await drain_member_sync(
                session,
                audiences=self._audiences(),
                targets=targets,
                now=dt.datetime.now(dt.UTC),
                deadline=deadline,
            )
            await session.commit()
        return {
            "members_synced": counts["synced"] + counts["removed"],
            "members_failed": counts["failed"],
        }

    async def _reconcile_emailit_members(self, *, dry_run: bool) -> dict[str, int]:
        """Queue a sync for every member Emailit disagrees with (decision 377);
        the hourly sweep sends them. A dry run counts and queues nothing.
        **Skipped while the sync is off**, so the schedule can be on first."""
        targets = self._member_audiences()
        if targets is None:
            logger.info("emailit member reconcile skipped: the sync is off")
            return {"members": 0, "drifted": 0, "unknown": 0}
        async with self._engine() as engine, AsyncSession(engine) as session:
            counts = await reconcile_members(
                session, audiences=self._audiences(), targets=targets, settings=self.settings
            )
            if dry_run:
                await session.rollback()
            else:
                await session.commit()
            return counts

    async def _credit_reminders(self, *, dry_run: bool) -> dict[str, int]:
        async with self._engine() as engine:
            factory = create_session_factory(engine)
            async with factory() as session:
                now = dt.datetime.now(dt.UTC)
                if dry_run:
                    owed = 0
                    for reminder in CREDIT_REMINDERS:
                        owed += len(await expiring_soon(session, reminder, now=now))
                    return {"reminders": owed}
                queued = await remind_about_expiring_credits(session, now=now)
                await session.commit()
                return {"reminders": queued}

    async def _monthly_credits(self, *, dry_run: bool) -> dict[str, int]:
        async with self._engine() as engine:
            factory = create_session_factory(engine)
            async with factory() as session:
                if dry_run:
                    return {
                        "grants": await owed_count(
                            session,
                            now=dt.datetime.now(dt.UTC),
                            ladder=credit_ladder(self.settings),
                        )
                    }
                # The ladder from *these* settings rather than the process cache.
                # `RuntimeJobs` is the composition root the script used to be, so
                # the choice belongs here (settled decision #44).
                granted = await grant_monthly_credits(
                    session,
                    now=dt.datetime.now(dt.UTC),
                    ladder=credit_ladder(self.settings),
                )
                await session.commit()
                return {"grants": granted}

    async def _expire_credits(self, *, dry_run: bool) -> dict[str, int]:
        async with self._engine() as engine:
            factory = create_session_factory(engine)
            async with factory() as session:
                now = dt.datetime.now(dt.UTC)
                if dry_run:
                    return {"expired_lots": await expirable_credit_count(session, now=now)}
                expired = await expire_credits(session, now=now)
                await session.commit()
                return {"expired_lots": expired}

    def _fetch_catalogue(self) -> Any:
        if self.institution_file:
            return FileCatalogue(self.institution_file).fetch()
        with httpx.Client(timeout=CATALOGUE_TIMEOUT, follow_redirects=True) as client:
            return HipolabsCatalogue(client).fetch()

    async def _sync_institutions(self, *, dry_run: bool) -> dict[str, int]:
        # The source adapter is intentionally synchronous. Moving it to a worker
        # keeps a 10k-row network fetch and JSON decode off Railway's ASGI loop.
        catalogue = await asyncio.to_thread(self._fetch_catalogue)
        rows: list[CatalogueRow] = []
        refusals: list[str] = []
        for record in catalogue.records:
            try:
                rows.append(to_catalogue_row(record))
            except CatalogueError as exc:
                refusals.append(str(exc))
        self.report(f"catalogue      {len(catalogue.records)} records")
        self.report(f"commit         {catalogue.source_commit or '(unknown)'}")
        self.report(f"usable rows    {len(rows)}")
        if refusals:
            self.report(f"refused        {len(refusals)}")
            for detail in refusals[:10]:
                self.report(f"   {detail}")
        if not rows:
            raise ValidationError("the institution catalogue has no usable rows")
        if dry_run:
            self.report("\ndry run — nothing written")
            return {"catalogue_records": len(catalogue.records), "usable_rows": len(rows)}

        async with self._engine() as engine:
            async with engine.begin() as connection:
                countries = await country_ids(connection)
                async with timestamps_from_source_across(connection, INSTITUTION_TABLES):
                    mirrored = await mirror(
                        connection, rows, countries, synced_at=dt.datetime.now(dt.UTC)
                    )
                    links = await link_education(connection)
            return {
                "catalogue_records": len(catalogue.records),
                "usable_rows": len(rows),
                "refused_rows": len(refusals),
                "mirrored": mirrored.written,
                "linked": links.linked,
                "unmatched": len(links.unmatched),
                "ambiguous": len(links.ambiguous),
            }
