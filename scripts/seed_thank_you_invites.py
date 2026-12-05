"""Create a thank-you campaign's invites and push each mentee to Emailit (decision 372).

    railway run uv run python scripts/seed_thank_you_invites.py            # dry run: counts
    railway run uv run python scripts/seed_thank_you_invites.py --apply   # THANK_YOU_AUDIENCE_ID
    railway run uv run python scripts/seed_thank_you_invites.py --apply --audience-id aud_x
    railway run uv run python scripts/seed_thank_you_invites.py --apply --expires 2027-01-31
    railway run uv run python scripts/seed_thank_you_invites.py --window-months 18 --wave 2

``--wave <name>`` (`thank_you_videos.WAVE_RULE`) marks a later wave of the
same campaign: its contacts get the trigger tag ``ty-send-<campaign>-wave-<name>``
(`thank_you_videos.send_tag`), so they start their own automation. Nothing else
changes: a mentee invited in any earlier wave is skipped, and the campaign and
mentor tags are the campaign's. The dry run prints the trigger tag. **Build and
turn on the automation for that tag before ``--apply``**, with the ask's 3- and
6-day reminders: a contact already holding the tag never starts one built later.

The links stop at the end (UTC) of ``--expires``, else of THANK_YOU_EXPIRES_ON;
with neither, ``--apply`` refuses. Each mentee's Emailit contact carries
``session_count`` and ``session_minutes`` (their completed sessions with the
mentor, all time, and those sessions' minutes) and the same ready to print,
``sessions_text`` and ``minutes_text`` (`thank_you_videos.session_facts`).

Who is invited is `domain.thank_you_videos.choose_invites`; the read and the
write are `infra.db.thank_you_invites`, whose docstring says how a re-run and a
failed push behave. **Safe to re-run**: a mentee already invited in the
campaign is skipped, and one whose push failed has no invite and is tried
again. The dry run prints counts and mentors' first names only, never a mentee.

Exit 2 when an invite failed, a mentor has no first name, or an opt-out or an
invite needs a person (the ids are printed): a person looks.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
from collections import Counter

from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import get_settings
from app.domain.thank_you_videos import (
    DEFAULT_CAMPAIGN,
    DEFAULT_TOP,
    DEFAULT_WINDOW_MONTHS,
    WAVE_RULE,
    assign_mentors,
    choose_invites,
    end_of_day,
    wave_name,
    window_start,
)
from app.infra.clients.emailit_audiences import AudiencesPort, NullAudiences, audiences_for
from app.infra.clients.shared_platforms import Reach, recipient_guard
from app.infra.db.engine import create_database_engine, create_session_factory
from app.infra.db.thank_you_invites import (
    SeedCampaign,
    campaign_invites,
    create_and_push_invites,
    invite_candidates,
)
from app.infra.etl.cli import EXIT_OK, EXIT_REFUSED, EXIT_UNRESOLVED, configure_streams

NO_NAME = "(no first name: held back)"
RESTORE_BY_HAND = "restore the opt-out by hand in Emailit; do not re-run for this person"
CHECK_TRIGGER = (
    "check in Emailit whether {tag} was applied; if not, add it by hand; "
    "do not re-run for this person"
)
UNSET_EXPIRY = "unset: --apply refuses"
DELETE_BY_HAND = "delete this thank_you_video_invites row by hand; its link was never sent"
AUTOMATION_FIRST = (
    "its Emailit automation must be live before --apply (with the 3- and 6-day reminders); "
    "a contact already holding the tag never starts one built later"
)


async def run(
    *,
    engine: AsyncEngine,
    audiences: AudiencesPort,
    apply: bool,
    campaign: SeedCampaign,
    window_months: int,
    top: int,
    now: dt.datetime,
    reaches: Reach | None,
) -> int:
    factory = create_session_factory(engine)
    async with factory() as session:
        found = await invite_candidates(session, since=window_start(now, window_months), now=now)
        invited = await campaign_invites(session, campaign.name)
    new = choose_invites(found.pairs, top=top, invited=invited)
    print(f"pairs found          {len(found.pairs)}")
    print(f"mentees assigned     {len(assign_mentors(found.pairs))}")
    print(f"already invited      {len(invited)} (in this campaign, any run)")
    print(f"invites to create    {len(new)}")
    stops = campaign.expires_at
    print(f"links stop at        {f'{stops:%Y-%m-%d %H:%M} UTC' if stops else UNSET_EXPIRY}")
    print(f"trigger tag          {campaign.trigger}")
    print(f"   {AUTOMATION_FIRST}")
    per_mentor = Counter(pair.mentor_id for pair in new)
    for mentor_id, n in sorted(per_mentor.items(), key=lambda item: (-item[1], str(item[0]))):
        name = (found.people[mentor_id].first_name or "").strip() or NO_NAME
        print(f"   {name}  {n}")
    if not apply:
        print("dry run: nothing written or sent")
        return EXIT_OK
    report = await create_and_push_invites(
        factory, new, found.people, campaign=campaign, audiences=audiences, reaches=reaches
    )
    print(f"created              {report.created}")
    print(f"already invited      {report.already_invited}")
    print(f"opted out (kept)     {report.unsubscribed}")
    print(f"not listed here      {report.outside_production}")
    print(f"failed (re-run)      {report.failed}")
    print(f"mentor has no name   {report.no_mentor_name}")
    print(f"opt-out to restore   {len(report.manual_restore)}")
    for mentee_id in report.manual_restore:
        print(f"   {mentee_id}: {RESTORE_BY_HAND}")
    print(f"invite to delete     {len(report.manual_cleanup)}")
    for invite_id in report.manual_cleanup:
        print(f"   {invite_id}: {DELETE_BY_HAND}")
    print(f"trigger to check     {len(report.trigger_unknown)}")
    for invite_id in report.trigger_unknown:
        print(f"   {invite_id}: {CHECK_TRIGGER.format(tag=campaign.trigger)}")
    needs_a_person = (
        report.failed
        or report.no_mentor_name
        or report.manual_restore
        or report.manual_cleanup
        or report.trigger_unknown
    )
    return EXIT_UNRESOLVED if needs_a_person else EXIT_OK


async def _main(args: argparse.Namespace) -> int:
    settings = get_settings()
    audiences = audiences_for(settings)
    # One audience for the seed and the reminders: the setting, unless named here.
    audience_id = args.audience_id or settings.thank_you_audience_id
    # The flag, else the setting; never a built-in date (a stale one sends
    # live links that die early).
    expires_on = args.expires or settings.thank_you_expires_on
    if args.apply:
        if not audience_id:
            print("--apply needs --audience-id or THANK_YOU_AUDIENCE_ID")
            return EXIT_REFUSED
        if expires_on is None:
            print("--apply needs --expires or THANK_YOU_EXPIRES_ON: the links would never stop")
            return EXIT_REFUSED
        if isinstance(audiences, NullAudiences):
            print("--apply needs EMAILIT_API_KEY: nothing would reach Emailit")
            return EXIT_REFUSED
        if not settings.app_base_url:
            print("--apply needs APP_BASE_URL: the links would have no origin")
            return EXIT_REFUSED
    campaign = SeedCampaign(
        name=args.campaign,
        audience_id=audience_id or "",
        expires_at=end_of_day(expires_on) if expires_on else None,
        app_base_url=settings.app_base_url or "",
        wave=args.wave,
    )
    engine = create_database_engine(settings)
    try:
        return await run(
            engine=engine,
            audiences=audiences,
            apply=args.apply,
            campaign=campaign,
            window_months=args.window_months,
            top=args.top,
            now=dt.datetime.now(dt.UTC),
            reaches=recipient_guard(settings),
        )
    finally:
        await engine.dispose()


def parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Write and push; default dry run.")
    parser.add_argument("--campaign", default=DEFAULT_CAMPAIGN)
    parser.add_argument(
        "--audience-id",
        help="The Emailit audience; THANK_YOU_AUDIENCE_ID if not given. Needed with --apply.",
    )
    parser.add_argument("--window-months", type=int, default=DEFAULT_WINDOW_MONTHS)
    parser.add_argument("--top", type=int, default=DEFAULT_TOP, help="Mentees kept per mentor.")
    parser.add_argument(
        "--expires",
        type=dt.date.fromisoformat,
        help=(
            "Last day the links work, YYYY-MM-DD, through its end in UTC; "
            "THANK_YOU_EXPIRES_ON if not given. Needed with --apply."
        ),
    )
    parser.add_argument(
        "--wave",
        type=wave_name,
        help=(
            f"A later wave of the campaign, {WAVE_RULE}: its trigger tag is "
            "ty-send-<campaign>-wave-<wave>, everything else as before. Its Emailit "
            "automation must be live before --apply."
        ),
    )
    return parser


def main() -> int:
    args = parser().parse_args()
    configure_streams()
    return asyncio.run(_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
