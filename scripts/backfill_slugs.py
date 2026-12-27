"""Give every live account without a public handle one (owner, 2026-11-14).

    railway run uv run python scripts/backfill_slugs.py            # dry run
    railway run uv run python scripts/backfill_slugs.py --apply    # write

From the name where there is one, else a ``user-…`` placeholder that the
first name save replaces. Existing handles, imported ones included, are never
touched. Safe to re-run: a second run finds nothing to do. The rules are in
`app.domain.slugs` and `app.infra.db.slugs`; this only wires them up.

Exit 2 when an existing handle cannot be reached at /mentors/{handle} (off the
frontend's pattern, a bare route word, or shaped like an id):
a person decides what to do about it.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncEngine

from app.infra.db.slugs import SlugBackfill, backfill_slugs
from app.infra.etl.cli import EXIT_OK, EXIT_UNRESOLVED
from app.infra.jobs.cli import apply_parser, run_apply_cli, run_backfill, with_apply


def report(result: SlugBackfill) -> int:
    print(f"handles from names   {result.from_name}")
    print(f"placeholder handles  {result.placeholders}")
    print(f"existing handles the profile route cannot reach: {len(result.unservable)}")
    for slug in result.unservable:
        print(f"   {slug}")
    return EXIT_UNRESOLVED if result.unservable else EXIT_OK


async def run(*, apply: bool, engine: AsyncEngine) -> int:
    return await run_backfill(backfill_slugs, report, apply=apply, engine=engine)


def main() -> int:
    return run_apply_cli(
        with_apply(run), apply_parser(__doc__, apply_help="Write; without it, a dry run.")
    )


if __name__ == "__main__":
    raise SystemExit(main())
