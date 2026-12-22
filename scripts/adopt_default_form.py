"""Give the legacy load's untouched default offerings the default form and
name (decision 367).

    railway run uv run python scripts/adopt_default_form.py           # dry run
    railway run uv run python scripts/adopt_default_form.py --apply   # write

An offering qualifies while it is live, still named "General Mentorship", has
an empty description and has never had a question (`untouched_defaults`).
Each one is renamed to `DEFAULT_SESSION_TYPE_NAME` and given `DEFAULT_FORM`;
duration and description are kept. Each commits on its own, and is checked
again under a lock, so a mentor editing meanwhile wins. Safe to re-run: an
adopted offering no longer qualifies.

A dry run prints the count and ids only. ``--apply`` prints what happened to
each, and exits 1 if any was skipped because its mentor already has an
offering with the new name, which needs a person to decide.
"""

from __future__ import annotations

from collections import Counter
from functools import partial

from sqlalchemy.ext.asyncio import AsyncEngine

from app.infra.db.default_form import adopt_default_form, untouched_defaults
from app.infra.db.engine import create_session_factory
from app.infra.etl.cli import EXIT_OK, EXIT_REFUSED
from app.infra.jobs.cli import apply_parser, run_apply_cli


async def run(*, apply: bool, engine: AsyncEngine) -> int:
    sessions = create_session_factory(engine)
    async with sessions() as session:
        due = await untouched_defaults(session)
    print(f"untouched defaults: {len(due)}")
    for type_id in due:
        print(f"  {type_id}")
    if not apply:
        print("dry run: nothing changed")
        return EXIT_OK
    outcomes: Counter[str] = Counter()
    for type_id in due:
        async with sessions() as session:
            outcome = await adopt_default_form(session, type_id)
            await session.commit()
        outcomes[outcome] += 1
        if outcome != "adopted":
            print(f"  {type_id}: {outcome}")
    print(", ".join(f"{name}: {outcomes[name]}" for name in ("adopted", "name_taken", "changed")))
    return EXIT_REFUSED if outcomes["name_taken"] else EXIT_OK


def main() -> int:
    return run_apply_cli(
        lambda args: partial(run, apply=args.apply),
        apply_parser(__doc__, apply_help="Write; default is a dry run."),
    )


if __name__ == "__main__":
    raise SystemExit(main())
