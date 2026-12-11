"""Set up a year-end wrap edition (decision 379, PRD 32).

    railway run uv run python scripts/wrap_edition.py create --key mentor_2026 \\
        --kind mentor_letter --year 2026 --audience held_session --design v2
    railway run uv run python scripts/wrap_edition.py status --edition mentor_2026
    railway run uv run python scripts/wrap_edition.py status --edition mentor_2026 --to preview
    railway run uv run python scripts/wrap_edition.py set-flag --edition mentor_2026 \\
        quizzes=off slide_seconds=8 scenes.rating=off
    railway run uv run python scripts/wrap_edition.py override --edition mentor_2026 \\
        --mentor <user id> --hide rating --note "asked to hide the rating"

``create`` makes a draft; the window is the calendar year in UTC unless
``--window-start``/``--window-end`` say otherwise. ``status`` prints the
edition and its switches, and with ``--to`` moves it: draft → preview → live
→ archived, or preview back to draft (`domain.wraps.STATUS_MOVES`). A live
edition is turned off with ``set-flag enabled=off``, never moved back.
``set-flag`` takes ``name=on|off``, ``slide_seconds=N`` or
``scenes.<scene_key>=on|off``; every change applies on the next request, with
no deploy. ``override`` takes one mentor out (``--exclude``, back with
``--include``) or hides scenes for them alone (``--hide``, ``--show``); what is
not given is kept.

Every command writes at once; there is no dry run, because each changes one
row the team names. Exit 1 when a rule refuses it, with nothing written.
``MENTOR_WRAP_ENABLED`` must also be on for anyone to see an edition.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import uuid
from collections.abc import Callable, Sequence

from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import get_settings
from app.domain.enums import WrapAudience, WrapKind, WrapStatus
from app.domain.wraps import (
    WrapRuleError,
    design_version,
    edition_key,
    edition_year,
    effective_flags,
    parse_flag,
    scene_key,
)
from app.infra.db.engine import create_database_engine, create_session_factory
from app.infra.db.models.wraps import WrapEdition
from app.infra.db.wrap_editions import (
    NewEdition,
    create_edition,
    edition_by_key,
    move_status,
    set_flags,
    set_override,
)
from app.infra.etl.cli import EXIT_OK, EXIT_REFUSED, configure_streams


def _argument[T](check: Callable[[str], T]) -> Callable[[str], T]:
    """``check`` as an argparse type that shows the rule's own refusal; a plain
    ``ValueError`` would be replaced by argparse's generic message."""

    def checked(value: str) -> T:
        try:
            return check(value)
        except WrapRuleError as refused:
            raise argparse.ArgumentTypeError(str(refused)) from None

    checked.__name__ = check.__name__
    return checked


def _utc_day(value: str) -> dt.datetime:
    """``YYYY-MM-DD`` as the start of that day in UTC."""
    return dt.datetime.combine(dt.date.fromisoformat(value), dt.time(), tzinfo=dt.UTC)


def describe(edition: WrapEdition) -> list[str]:
    """The edition as ``status`` prints it: no person is named."""
    lines = [
        f"edition        {edition.key} ({edition.kind}, {edition.year})",
        f"status         {edition.status}",
        f"window         {edition.window_start:%Y-%m-%d} to {edition.window_end:%Y-%m-%d} (UTC, "
        "end excluded)",
        f"audience       {edition.audience_rule}",
        f"design         {edition.design_version}",
        f"live since     {f'{edition.live_at:%Y-%m-%d %H:%M} UTC' if edition.live_at else '-'}",
        f"content        {edition.content_version or 'not loaded'}",
        "switches",
    ]
    flags = effective_flags(edition.flags)
    scenes = flags.pop("scenes")
    lines += [f"   {name:<22}{_shown(value)}" for name, value in flags.items()]
    lines += [
        f"   scenes.{name:<15}{_shown(bool(value.get('enabled', True)))}"
        for name, value in sorted(scenes.items())
    ]
    return lines


def _shown(value: object) -> str:
    if isinstance(value, bool):
        return "on" if value else "off"
    return str(value)


async def run(engine: AsyncEngine, args: argparse.Namespace, *, now: dt.datetime) -> int:
    factory = create_session_factory(engine)
    async with factory() as session:
        try:
            if args.command == "create":
                edition = await create_edition(
                    session,
                    NewEdition(
                        key=args.key,
                        kind=args.kind,
                        year=args.year,
                        window_start=args.window_start or _utc_day(f"{args.year}-01-01"),
                        window_end=args.window_end or _utc_day(f"{args.year + 1}-01-01"),
                        audience_rule=args.audience,
                        design_version=args.design,
                    ),
                )
            elif args.command == "status" and args.to is None:
                found = await edition_by_key(session, args.edition)
                if found is None:
                    raise WrapRuleError(f"no edition {args.edition!r}")
                edition = found
            elif args.command == "status":
                edition = await move_status(session, args.edition, args.to, now=now)
            elif args.command == "set-flag":
                edition = await set_flags(session, args.edition, args.switches)
            else:
                await set_override(
                    session,
                    args.edition,
                    args.mentor,
                    excluded=args.excluded,
                    hide=args.hide,
                    show=args.show,
                    note=args.note,
                )
                found = await edition_by_key(session, args.edition)
                assert found is not None  # noqa: S101 - locked and found just above
                edition = found
                print(f"override       {args.mentor} set")
            await session.commit()
        except WrapRuleError as refused:
            await session.rollback()
            print(f"refused: {refused}")
            return EXIT_REFUSED
    for line in describe(edition):
        print(line)
    return EXIT_OK


def parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)

    create = commands.add_parser("create", help="Make a draft edition.")
    create.add_argument("--key", type=_argument(edition_key), required=True)
    create.add_argument("--kind", type=WrapKind, choices=list(WrapKind), required=True)
    create.add_argument("--year", type=_argument(edition_year), required=True)
    create.add_argument("--audience", type=WrapAudience, choices=list(WrapAudience), required=True)
    create.add_argument(
        "--design",
        type=_argument(design_version),
        required=True,
        help="The design version, e.g. v2.",
    )
    create.add_argument("--window-start", type=_utc_day, help="YYYY-MM-DD; default 1 Jan.")
    create.add_argument(
        "--window-end", type=_utc_day, help="YYYY-MM-DD, excluded; default 1 Jan next."
    )

    status = commands.add_parser("status", help="Show the edition, or move it with --to.")
    status.add_argument("--edition", type=_argument(edition_key), required=True)
    status.add_argument("--to", type=WrapStatus, choices=list(WrapStatus))

    flag = commands.add_parser("set-flag", help="Set switches: name=on|off, slide_seconds=N.")
    flag.add_argument("--edition", type=_argument(edition_key), required=True)
    flag.add_argument("switches", nargs="+", type=_argument(parse_flag), metavar="name=value")

    override = commands.add_parser("override", help="Exclude a mentor or hide scenes for them.")
    override.add_argument("--edition", type=_argument(edition_key), required=True)
    override.add_argument("--mentor", type=uuid.UUID, required=True, help="The mentor's user id.")
    excluded = override.add_mutually_exclusive_group()
    excluded.add_argument("--exclude", dest="excluded", action="store_const", const=True)
    excluded.add_argument("--include", dest="excluded", action="store_const", const=False)
    override.add_argument(
        "--hide", action="append", default=[], type=_argument(scene_key), metavar="SCENE"
    )
    override.add_argument(
        "--show", action="append", default=[], type=_argument(scene_key), metavar="SCENE"
    )
    override.add_argument("--note", help="Why, for the team; never logged.")
    return parser


async def _main(args: argparse.Namespace) -> int:
    engine = create_database_engine(get_settings())
    try:
        return await run(engine, args, now=dt.datetime.now(dt.UTC))
    finally:
        await engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    configure_streams()
    return asyncio.run(_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
