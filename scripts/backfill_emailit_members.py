"""Mirror every existing member to Emailit once (decision 377).

    railway run uv run python scripts/backfill_emailit_members.py            # dry run: counts
    railway run uv run python scripts/backfill_emailit_members.py --apply    # queue and send

The backfill is the nightly reconcile run against audiences that are still
empty: it lists both audiences, queues a sync for every member Emailit
disagrees with (`member_sync.reconcile_members`), and with ``--apply`` sends
them now instead of waiting for the hourly `sync-emailit-members` run. **Safe to re-run**: a member
already in step is not queued, and one already queued is not queued twice.

Needs the sync on and configured (`EMAILIT_MEMBER_SYNC_ENABLED`,
`EMAILIT_API_KEY` and this environment's two audience ids). The dry run reads
Emailit and the database and prints counts only, never a name or an address.
Exit 2 when a sync failed: the hourly run retries it, and a person looks if
it keeps failing (the outbox row keeps the error).
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
from collections import Counter

from app.core.config import get_settings, member_sync_gaps
from app.domain.member_sync import census
from app.infra.clients.emailit_audiences import audiences_for
from app.infra.db.engine import create_database_engine, create_session_factory
from app.infra.db.member_sync import member_audiences, member_facts, reconcile_members
from app.infra.db.outbox import drain_member_sync
from app.infra.etl.cli import EXIT_OK, EXIT_REFUSED, EXIT_UNRESOLVED, configure_streams

#: Members sent per round, each round committed; and rounds before leaving the
#: rest to the hourly run (100,000 members).
ROUND = 500
MAX_ROUNDS = 200


async def run(args: argparse.Namespace) -> int:
    settings = get_settings()
    targets = member_audiences(settings)
    if targets is None:
        reasons = member_sync_gaps(settings) or ["EMAILIT_MEMBER_SYNC_ENABLED is off"]
        print("refused: " + "; ".join(reasons))
        return EXIT_REFUSED
    audiences = audiences_for(settings)
    engine = create_database_engine(settings)
    factory = create_session_factory(engine)
    try:
        async with factory() as session:
            for name, count in census((await member_facts(session)).values(), targets).items():
                print(f"{name:<16} {count}")
            queued = await reconcile_members(
                session, audiences=audiences, targets=targets, settings=settings
            )
            print(f"already at emailit, unknown here  {queued['unknown']}")
            print(f"to sync                           {queued['drifted']}")
            if not args.apply:
                await session.rollback()
                print("dry run: nothing queued or sent")
                return EXIT_OK
            await session.commit()
        totals: Counter[str] = Counter()
        for _ in range(MAX_ROUNDS):
            async with factory() as session:
                sent = await drain_member_sync(
                    session,
                    audiences=audiences,
                    targets=targets,
                    now=dt.datetime.now(dt.UTC),
                    limit=ROUND,
                )
                await session.commit()
            totals.update(sent)
            # Stop at the first failure: a retry now would hit the same refusal.
            if sent["failed"] or not any(sent.values()):
                break
        for name in ("synced", "removed", "skipped", "opted_out", "failed"):
            print(f"{name:<16} {totals[name]}")
        return EXIT_UNRESOLVED if totals["failed"] else EXIT_OK
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Queue and send; default dry run.")
    configure_streams()
    return asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
