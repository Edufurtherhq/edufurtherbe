"""Publish every upcoming confirmed session's reminders again.

    railway run uv run python scripts/reschedule_session_reminders.py           # dry run
    railway run uv run python scripts/reschedule_session_reminders.py --apply   # publish

For reminders the scheduler refused when a session was confirmed: until
2026-12-03 production QStash was on the free plan, which refuses any message
more than 7 days ahead, so a booking confirmed further out lost its later
reminders and nothing retried them. This publishes each upcoming confirmed
session's reminders that are still ahead (`schedule_session_reminders`, the
same call a confirmation makes) to the same callback.

**Safe to re-run, and safe where a reminder was already scheduled**: the
callback re-reads the session and queues nothing unless it is still confirmed,
and the outbox queues each reminder once per session, kind and recipient
(`uq_outbox_events_reminder`), however many callbacks arrive. Nothing here
decides anything: the selection is `upcoming_confirmed`.

A dry run lists the sessions and how many reminders each would publish, by
id and time only. ``--apply`` refuses unless QStash and the public address are
configured.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt

from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import get_settings
from app.domain.notifications import session_reminders_for
from app.infra.clients.scheduler import (
    NullScheduler,
    SchedulerPort,
    callback_destination,
    scheduler_for,
)
from app.infra.db.engine import create_database_engine, create_session_factory
from app.infra.db.session_writer import (
    REMINDER_CALLBACK_PATH,
    schedule_session_reminders,
    upcoming_confirmed,
)
from app.infra.etl.cli import EXIT_OK, EXIT_REFUSED, configure_streams


async def run(
    *,
    apply: bool,
    engine: AsyncEngine,
    scheduler: SchedulerPort,
    callback_url: str,
    now: dt.datetime,
) -> int:
    async with create_session_factory(engine)() as session:
        upcoming = await upcoming_confirmed(session, now=now)
    planned = 0
    published = 0
    for session_id, starts_at in upcoming:
        due = [r.kind for r, _ in session_reminders_for(starts_at, now=now)]
        planned += len(due)
        line = f"  {starts_at.isoformat()}  {session_id}  {','.join(due) or '-'}"
        if apply and due:
            sent = await asyncio.to_thread(
                schedule_session_reminders,
                session_id,
                starts_at,
                scheduler=scheduler,
                callback_url=callback_url,
                now=now,
            )
            published += sent
            line += f"  published {sent}/{len(due)}"
        print(line)
    print(f"sessions: {len(upcoming)}, reminders still ahead: {planned}")
    if not apply:
        print("dry run: nothing published")
        return EXIT_OK
    print(f"published: {published} of {planned}")
    return EXIT_OK if published == planned else EXIT_REFUSED


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Publish; default is a dry run.")
    args = parser.parse_args()
    configure_streams()
    settings = get_settings()
    scheduler = scheduler_for(settings)
    callback_url = callback_destination(settings.public_base_url, REMINDER_CALLBACK_PATH)
    if args.apply and (isinstance(scheduler, NullScheduler) or not callback_url):
        print("refusing: not configured: QSTASH_TOKEN and PUBLIC_BASE_URL are both needed")
        return EXIT_REFUSED

    async def _main() -> int:
        engine = create_database_engine(settings)
        try:
            return await run(
                apply=args.apply,
                engine=engine,
                scheduler=scheduler,
                callback_url=callback_url or "",
                now=dt.datetime.now(dt.UTC),
            )
        finally:
            await engine.dispose()

    return asyncio.run(_main())


if __name__ == "__main__":
    raise SystemExit(main())
