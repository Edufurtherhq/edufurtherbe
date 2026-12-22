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

from functools import partial

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.infra.db.slugs import backfill_slugs
from app.infra.etl.cli import EXIT_OK, EXIT_UNRESOLVED
from app.infra.jobs.cli import apply_parser, run_apply_cli


async def run(*, apply: bool, engine: AsyncEngine) -> int:
    async with AsyncSession(engine) as session:
        result = await backfill_slugs(session, apply=apply)
        if apply:
            await session.commit()
        else:
            await session.rollback()
    print(f"handles from names   {result.from_name}")
    print(f"placeholder handles  {result.placeholders}")
    print(f"existing handles the profile route cannot reach: {len(result.unservable)}")
    for slug in result.unservable:
        print(f"   {slug}")
    print("written" if apply else "dry run: nothing written")
    return EXIT_UNRESOLVED if result.unservable else EXIT_OK


def main() -> int:
    return run_apply_cli(
        lambda args: partial(run, apply=args.apply),
        apply_parser(__doc__, apply_help="Write; without it, a dry run."),
    )


if __name__ == "__main__":
    raise SystemExit(main())
