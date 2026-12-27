"""Fill the degree level of entries a form saved without one (decision 395).

    railway run uv run python scripts/backfill_degree_levels.py            # dry run
    railway run uv run python scripts/backfill_degree_levels.py --apply    # write

Read from the entry's abbreviation ("PhD" is a doctorate). Only entries made in
this app, never imported ones, and never one that has a level. Safe to re-run:
a second run finds nothing to do. The rules are in `app.domain.degrees` and
`app.infra.db.degree_levels`; this only wires them up.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncEngine

from app.infra.db.degree_levels import LevelBackfill, backfill_degree_levels
from app.infra.etl.cli import EXIT_OK
from app.infra.jobs.cli import apply_parser, run_apply_cli, run_backfill, with_apply


def report(result: LevelBackfill) -> int:
    for name, count in sorted(result.filled.items()):
        print(f"{name:<12} {count}")
    print(f"total        {sum(result.filled.values())}")
    print(f"abbreviations no level offers: {', '.join(result.unknown) or 'none'}")
    return EXIT_OK


async def run(*, apply: bool, engine: AsyncEngine) -> int:
    return await run_backfill(backfill_degree_levels, report, apply=apply, engine=engine)


def main() -> int:
    return run_apply_cli(
        with_apply(run), apply_parser(__doc__, apply_help="Write; without it, a dry run.")
    )


if __name__ == "__main__":
    raise SystemExit(main())
