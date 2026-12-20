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
``MENTOR_WRAP_ENABLED`` (a letter edition) or ``PLATFORM_WRAP_ENABLED`` (a
platform edition) must also be on for anyone to see it.

    railway run uv run python scripts/wrap_edition.py report --edition mentor_2026 > mentors.csv
    railway run uv run python scripts/wrap_edition.py report --edition mentor_2026 --quotes \\
        > quotes.csv

``report`` writes nothing. It prints a CSV for the team: every mentor in the
letter audience with their figures, the most minutes first, marked when
excluded or counted in UTC for want of a time zone, and with ``cannot_fill``
naming why stored words no longer fill the live figures (that mentor sees no
letter until the file is fixed and loaded again). It also shows how far each
mentor got (``first_opened_at``, ``last_scene_key``, ``goals_set_at``,
``sealed_at``, blank when not yet) and ``letter_email``, the "your letter is
ready" email's outbox status (``pending``, ``sent``, ``failed``, ``skipped``;
blank when never queued). With ``--quotes``, the
reviews the PM may quote instead. A mentee is never named in either, and
no cell can run as a formula when opened in a spreadsheet. For a platform
edition it prints the headline figures instead: held, booked (every request)
and, for reference, the requests that went ahead or still may.

    railway run uv run python scripts/wrap_edition.py invite --edition platform_2026 \\
        --path /wraps/platform_2026
    railway run uv run python scripts/wrap_edition.py invite --edition mentor_2026 \\
        --path "/dashboard?wrap=2026" --apply

``invite`` sends the edition's one entry email. For a platform edition it
invites every approved mentor with no letter this year
(``wrap_platform_invite``); for a letter edition it tells every mentor whose
letter shows that it is ready (``wrap_letter_ready``), counting apart those
excluded, with no words, whose words ``cannot_fill`` (as ``report`` names
them) or who can no longer be emailed. A dry run unless ``--apply``: it
prints counts only, never a name or an address. It is refused unless the
edition is live, switched on with ``entry_email`` on (and ``platform_wrap`` for
a platform edition), and its setting is on: ``PLATFORM_WRAP_ENABLED`` or
``MENTOR_WRAP_ENABLED``. ``--allow-preview`` accepts a preview edition outside
production, where only the allowed test inboxes receive anything. ``--apply``
also needs ``EMAIL_TEMPLATES`` to map the email (for the letter,
``"wrap_letter_ready":"emailit:tem_4NOLxDfFSAY2qizQo5BOoNEfJqY"``); it queues
one email per mentor and edition, so running it again queues only who is new,
and the hourly settle run sends them, checking each again first.
``set-flag entry_email=off`` cancels what is still queued: those mentors are
not queued again.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import datetime as dt
import sys
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path

import yaml
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.config import Settings, get_settings
from app.domain.enums import WrapAudience, WrapKind, WrapStatus
from app.domain.mentor_stats import Window
from app.domain.spreadsheets import safe_cell
from app.domain.wrap_content import ContentError, parse_file
from app.domain.wrap_scenes import scenes
from app.domain.wraps import (
    WrapRuleError,
    design_version,
    edition_key,
    edition_year,
    effective_flags,
    invite_path,
    parse_flag,
    scene_key,
)
from app.infra.db.engine import create_database_engine, create_session_factory
from app.infra.db.models.wraps import MentorWrapState, WrapEdition
from app.infra.db.wrap_content import letter_rows, load_content
from app.infra.db.wrap_editions import (
    NewEdition,
    create_edition,
    edition_by_key,
    move_status,
    set_flags,
    set_override,
    states,
)
from app.infra.db.wrap_email_state import check_entry_edition, check_template, entry_email
from app.infra.db.wrap_emails import entry_email_status, queue_emails, recipients
from app.infra.db.wrap_figures import audience_figures, quote_candidates
from app.infra.db.wrap_platform import booked_went_ahead, platform_year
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


def _when(at: dt.datetime | None) -> str:
    return "" if at is None else at.isoformat()


def _progress(state: MentorWrapState | None) -> tuple[str, str, str, str]:
    """How far the mentor got with their letter, blank where they have not."""
    if state is None:
        return ("", "", "", "")
    return (
        _when(state.first_opened_at),
        state.last_scene_key or "",
        _when(state.goals_set_at),
        _when(state.sealed_at),
    )


MENTOR_COLUMNS = (
    "mentor_id",
    "first_name",
    "handle",
    "excluded",
    "hidden_scenes",
    "scenes",
    "has_content",
    "time_zone",
    "sessions",
    "minutes",
    "mentees",
    "returning",
    "active_months",
    "busiest_month",
    "favourite_day",
    "share_pct",
    "topics",
    "rating",
    "reviews",
    "all_time_sessions",
    "all_time_mentees",
    "months_mentoring",
    "tier",
    "archetype",
    "joining_badge",
    "activity_badge",
    "day_badge",
    "first_opened_at",
    "last_scene_key",
    "goals_set_at",
    "sealed_at",
    "letter_email",
    "cannot_fill",
)
QUOTE_COLUMNS = ("mentor_id", "first_name", "review_id", "recommend_score", "written", "text")


async def _platform_report(session: AsyncSession, window: Window) -> None:
    """The Platform wrap's headline figures, one ``name value`` a line: held
    beside booked (every request, what the wrap shows) and, for reference
    only, the requests that went ahead or still may (owner, 11 Dec)."""
    figures, _ = await platform_year(session, window)
    lines = {
        "held": figures.sessions,
        "booked_every_request": figures.sessions_booked,
        "booked_went_ahead": await booked_went_ahead(session, window),
        "share_of_all_time_pct": figures.share_of_all_time_pct,
        "mentors": figures.mentors,
        "mentees": figures.mentees,
        "pairs": figures.pairs,
        "minutes": figures.minutes,
    }
    for name, value in lines.items():
        print(f"{name:<24}{value}")


async def report(
    engine: AsyncEngine, key: str, *, quotes: bool, now: dt.datetime, app_base_url: str | None
) -> int:
    """Print the edition's letter mentors, or their quote candidates, as CSV;
    for a platform edition, its headline figures."""
    factory = create_session_factory(engine)
    async with factory() as session:
        edition = await edition_by_key(session, key)
        if edition is None:
            print(f"refused: no edition {key!r}")
            return EXIT_REFUSED
        window = Window(edition.window_start, edition.window_end)
        if edition.kind == WrapKind.PLATFORM:
            if quotes:
                print("refused: --quotes is for a mentor letter edition; platform quotes are")
                print("         chosen from the letter edition's report --quotes")
                return EXIT_REFUSED
            await _platform_report(session, window)
            return EXIT_OK
        flags = effective_flags(edition.flags)
        writer = csv.writer(sys.stdout, lineterminator="\n")

        def row(cells: Sequence[object]) -> None:
            writer.writerow([safe_cell(cell) for cell in cells])

        if quotes:
            row(QUOTE_COLUMNS)
            for wrap in await audience_figures(session, window, year=edition.year, now=now):
                for quote in await quote_candidates(session, wrap.mentor_id, window):
                    row(
                        (
                            wrap.mentor_id,
                            wrap.first_name,
                            quote.review_id,
                            quote.recommend_score,
                            quote.created_at.date(),
                            quote.text,
                        )
                    )
            return EXIT_OK
        row(MENTOR_COLUMNS)
        progress = await states(session, edition.id)
        emailed = await entry_email_status(
            session, edition, entry_email(edition.kind, reminder=False)
        )
        for found in await letter_rows(session, edition, now=now, app_base_url=app_base_url):
            wrap, override = found.wrap, found.override
            f, hidden = wrap.figures, override.hide_scenes if override else ()
            state = progress.get(wrap.mentor_id)
            row(
                (
                    wrap.mentor_id,
                    wrap.first_name,
                    wrap.handle,
                    _shown(found.excluded),
                    " ".join(hidden),
                    " ".join(scenes(f, wrap.doc, flags, hidden)),
                    _shown(found.entry is not None),
                    f"{wrap.zone.key} (fallback)" if wrap.zone_fallback else wrap.zone.key,
                    f.sessions,
                    f.minutes,
                    f.mentees,
                    f.returning,
                    f.active_months,
                    f.busiest_month,
                    f.favourite_day,
                    "" if f.share_pct is None else f.share_pct,
                    " ".join(f"{t.slug}:{t.pct}" for t in f.topics),
                    "" if f.rating is None else f.rating.value,
                    0 if f.rating is None else f.rating.count,
                    f.all_time.sessions,
                    f.all_time.mentees,
                    f.all_time.months,
                    wrap.doc.tier,
                    "" if wrap.doc.archetype is None else wrap.doc.archetype.key,
                    # One column per category: a year with no session has no
                    # day badge, and its column stays, empty.
                    *(
                        {b.category: b.key for b in wrap.doc.stamps}.get(category, "")
                        for category in ("joining", "activity", "day")
                    ),
                    *_progress(state),
                    emailed.get(wrap.mentor_id, ""),
                    found.unfilled,
                )
            )
    return EXIT_OK


async def load(
    engine: AsyncEngine, key: str, path: Path, *, app_base_url: str | None, now: dt.datetime
) -> int:
    """Check the content file and load it, or print every reason it is refused."""
    if not app_base_url:
        print("refused: APP_BASE_URL is not set, so no profile link can be made")
        return EXIT_REFUSED
    factory = create_session_factory(engine)
    async with factory() as session:
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            parsed = parse_file(raw, edition=key)
            loaded = await load_content(session, key, parsed, app_base_url=app_base_url, now=now)
            await session.commit()
        except (OSError, yaml.YAMLError) as unreadable:
            print(f"refused: cannot read {path}: {unreadable}")
            return EXIT_REFUSED
        except ContentError as refused:
            await session.rollback()
            print(f"refused: {len(refused.problems)} problem(s), nothing loaded")
            for problem in refused.problems:
                print(f"  - {problem}")
            return EXIT_REFUSED
        except WrapRuleError as refused:
            await session.rollback()
            print(f"refused: {refused}")
            return EXIT_REFUSED
    print(f"loaded         {loaded.mentors} mentor(s), version {parsed.content_version}")
    for mentor in loaded.without_entry:
        print(f"no entry       {mentor} is in the audience but not the file: no letter")
    return EXIT_OK


async def invite(
    engine: AsyncEngine,
    key: str,
    path: str,
    settings: Settings,
    *,
    apply: bool,
    allow_preview: bool,
    reminder: bool,
    now: dt.datetime,
    app_base_url: str | None,
) -> int:
    """Count, or with ``apply`` queue, the edition's entry email: the Platform
    wrap's invitation (or with ``reminder`` its reminder), or the letter's
    "your letter is ready"."""
    factory = create_session_factory(engine)
    async with factory() as session:
        edition = await edition_by_key(session, key)
        try:
            if edition is None:
                raise WrapRuleError(f"no edition {key!r}")
            check_entry_edition(edition, settings, allow_preview=allow_preview)
            email = entry_email(edition.kind, reminder=reminder)
            if apply:
                check_template(settings, email)
        except WrapRuleError as refused:
            print(f"refused: {refused}")
            return EXIT_REFUSED
        found = await recipients(session, edition, email, path, now=now, app_base_url=app_base_url)
        for name, count in found.counts.items():
            print(f"{name:<15}{count}")
        print(f"{'already_queued':<15}{len(found.recipients) - len(found.new)}")
        print(f"{'queued' if apply else 'would_queue':<15}{len(found.new)}")
        if apply:
            await queue_emails(session, edition, email, found, allow_preview=allow_preview)
            await session.commit()
    return EXIT_OK


async def run(
    engine: AsyncEngine,
    args: argparse.Namespace,
    *,
    now: dt.datetime,
    app_base_url: str | None = None,
    settings: Settings | None = None,
) -> int:
    if args.command == "invite":
        return await invite(
            engine,
            args.edition,
            args.path,
            settings or get_settings(),
            apply=args.apply,
            allow_preview=args.allow_preview,
            reminder=args.reminder,
            now=now,
            app_base_url=app_base_url,
        )
    if args.command == "report":
        return await report(
            engine, args.edition, quotes=args.quotes, now=now, app_base_url=app_base_url
        )
    if args.command == "load-content":
        return await load(engine, args.edition, args.file, app_base_url=app_base_url, now=now)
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

    content = commands.add_parser("load-content", help="Check the PM's YAML file and load it.")
    content.add_argument("--edition", type=_argument(edition_key), required=True)
    content.add_argument("--file", type=Path, required=True, help="content/wraps/<key>.yaml")

    listing = commands.add_parser(
        "report",
        help="Print the letter mentors as CSV, or a platform edition's figures; writes nothing.",
    )
    listing.add_argument("--edition", type=_argument(edition_key), required=True)
    listing.add_argument("--quotes", action="store_true", help="Print quote candidates instead.")

    invitation = commands.add_parser(
        "invite",
        help="Email the edition's mentors: the Platform wrap's invitation, or 'your letter "
        "is ready'.",
    )
    invitation.add_argument("--edition", type=_argument(edition_key), required=True)
    invitation.add_argument(
        "--path",
        type=_argument(invite_path),
        required=True,
        help="The email's page in the app: the Platform wrap's, or /dashboard?wrap=2026.",
    )
    invitation.add_argument("--apply", action="store_true", help="Queue them; else a dry run.")
    invitation.add_argument(
        "--reminder",
        action="store_true",
        help="The Platform wrap's reminder, once per mentor, to every approved mentor.",
    )
    invitation.add_argument(
        "--allow-preview", action="store_true", help="Accept a preview edition outside production."
    )
    return parser


async def _main(args: argparse.Namespace) -> int:
    engine = create_database_engine(get_settings())
    try:
        settings = get_settings()
        return await run(
            engine, args, now=dt.datetime.now(dt.UTC), app_base_url=settings.app_base_url
        )
    finally:
        await engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    configure_streams()
    return asyncio.run(_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
