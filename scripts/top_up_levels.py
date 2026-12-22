"""Top the mentees decision 370 lifted up to their new level for this month, now.

    railway run uv run python scripts/top_up_levels.py           # dry run: who and how much
    railway run uv run python scripts/top_up_levels.py --apply   # pay it

The 1st pays everyone their new level anyway; this pays it at once, **only to
those the rule change lifted** (`lifted_by_attending`: onboarded, attended,
not already unlocked). Anybody else below their level, such as a migrated
mentee whose cutover opening balance was under it, is left to the 1st (owner,
2026-11-25). Nothing here decides anything: who is owed and how much is
`owed_top_ups`, the arithmetic the 1st and every top-up use, and the payment
is `top_up_everyone`, under the same per-user locks.

**Safe to re-run**: a month already at its level owes nothing, spent or not.
Silent, as the top-up at a settlement is. One transaction.
"""

from __future__ import annotations

import datetime as dt
from collections import Counter
from collections.abc import Mapping
from functools import partial
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings, get_settings
from app.domain.credits import credit_ladder, lifted_by_attending
from app.infra.db.credit_grants import owed_top_ups, top_up_everyone
from app.infra.db.engine import create_session_factory
from app.infra.etl.cli import EXIT_OK
from app.infra.jobs.cli import apply_parser, run_apply_cli


def _summary(paid: Mapping[UUID, int]) -> str:
    by_amount = Counter(paid.values())
    parts = ", ".join(f"{n} owed {amount}" for amount, n in sorted(by_amount.items()))
    return f"{len(paid)} mentees, {sum(paid.values())} credits" + (f" ({parts})" if parts else "")


async def run(*, apply: bool, engine: AsyncEngine, settings: Settings, now: dt.datetime) -> int:
    ladder = credit_ladder(settings)
    async with create_session_factory(engine)() as session:
        if not apply:
            owed = await owed_top_ups(session, now=now, ladder=ladder, among=lifted_by_attending)
            print(f"owed now: {_summary(owed)}")
            print("dry run: nothing paid")
            return EXIT_OK
        paid = await top_up_everyone(session, now=now, ladder=ladder, among=lifted_by_attending)
        await session.commit()
    print(f"paid: {_summary(paid)}")
    return EXIT_OK


def main() -> int:
    return run_apply_cli(
        lambda args: partial(
            run, apply=args.apply, settings=get_settings(), now=dt.datetime.now(dt.UTC)
        ),
        apply_parser(__doc__, apply_help="Pay it; default is a dry run."),
    )


if __name__ == "__main__":
    raise SystemExit(main())
