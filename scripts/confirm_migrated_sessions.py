"""Confirm, in the new app, the upcoming sessions the legacy load brought in
(decision 366).

    railway run uv run python scripts/confirm_migrated_sessions.py           # dry run
    railway run uv run python scripts/confirm_migrated_sessions.py --apply   # confirm

The load writes a confirmed session but none of what a confirmation does, so
each one is put through `on_confirmed` and the setup it queues, as a booking or
`/accept` is: its own EduFurther video room (or the venue its offering names
now, replacing the mentor's personal room the load left), a calendar invite to
both parties linking the session page, and the four reminders. Nothing here
decides anything.

A dry run (the default) lists the sessions by start time and id, nothing else.
``--apply`` refuses unless rooms, the calendar, QStash and both public
addresses are configured, because any missing one would confirm a session with
no room, no invite or no reminders. Each session is saved, then set up. The run
names any whose setup did not finish and exits 1; the hourly settlement retries
those (decision 401), and a rerun is safe too: what was already made is read
back rather than made twice. Never delete an invite to have it made again: a
removed event keeps its id, so every later try would fail for that session.
"""

from __future__ import annotations

import argparse
import datetime as dt
from functools import partial

from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings, get_settings
from app.infra.clients.meetings import NullCalendar, NullRooms
from app.infra.clients.scheduler import NullScheduler
from app.infra.db.engine import create_session_factory
from app.infra.db.session_setups import drain_setups, unfinished_setups
from app.infra.db.session_writer import (
    FollowUps,
    follow_ups_for,
    migrated_to_confirm,
    on_confirmed,
    set_up_session,
)
from app.infra.etl.cli import EXIT_OK, EXIT_REFUSED
from app.infra.jobs.cli import EngineWork, apply_parser, run_apply_cli


def missing(follow_ups: FollowUps) -> list[str]:
    """What is not configured, by setting name. Empty when all is in place."""
    gaps = []
    if isinstance(follow_ups.rooms, NullRooms):
        gaps.append("DAILY_API_KEY")
    if isinstance(follow_ups.calendar, NullCalendar):
        gaps.append("GOOGLE_OAUTH_CLIENT_ID/SECRET + GOOGLE_CALENDAR_REFRESH_TOKEN")
    if isinstance(follow_ups.scheduler, NullScheduler):
        gaps.append("QSTASH_TOKEN")
    if not follow_ups.callback_url:
        gaps.append("PUBLIC_BASE_URL")
    if not follow_ups.app_base_url:
        gaps.append("APP_BASE_URL")
    return gaps


async def run(
    *, apply: bool, engine: AsyncEngine, follow_ups: FollowUps, settings: Settings
) -> int:
    sessions = create_session_factory(engine)
    now = dt.datetime.now(dt.UTC)
    async with sessions() as session:
        due = await migrated_to_confirm(session, now=now)
    print(f"to confirm: {len(due)}")
    for session_id, starts_at in due:
        print(f"  {starts_at.isoformat()}  {session_id}")
    if not apply:
        print("dry run: nothing changed")
        return EXIT_OK
    set_up = partial(set_up_session, follow_ups=follow_ups)
    async with sessions() as session:
        for session_id, _ in due:
            await on_confirmed(session, session_id, settings=settings)
            await session.commit()
            await drain_setups(session, set_up=set_up, entity_id=session_id)
        gaps = await unfinished_setups(session, [session_id for session_id, _ in due])
    print(f"confirmed: {len(due)}, incomplete: {len(gaps)}")
    for session_id, gap in gaps:
        print(f"  {session_id}: {gap}")
    return EXIT_REFUSED if gaps else EXIT_OK


def start(args: argparse.Namespace) -> EngineWork | int:
    settings = get_settings()
    follow_ups = follow_ups_for(settings)
    if args.apply and (gaps := missing(follow_ups)):
        print(f"refusing: not configured: {', '.join(gaps)}")
        return EXIT_REFUSED
    return partial(run, apply=args.apply, follow_ups=follow_ups, settings=settings)


def main() -> int:
    return run_apply_cli(
        start, apply_parser(__doc__, apply_help="Confirm them; default is a dry run.")
    )


if __name__ == "__main__":
    raise SystemExit(main())
