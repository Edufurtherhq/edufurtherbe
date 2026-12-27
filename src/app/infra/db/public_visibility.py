"""What the public may see, written once.

Two endpoints now answer questions about a mentor without a viewer to scope to —
their session types and their bookable slots — and both stand or fall on the
same rule. A second copy of it would be non-negotiable #8 in its most dangerous
form: not a duplicated constant but a duplicated **control**, where each copy
makes the other untestable and a reader trusts whichever the comment points at.
This repository has already shipped that shape once, in `list_session_events`,
and a mutation batch is what found it.

So the predicates live here and nowhere else, and a mutation to either of them
turns both endpoints' tests red.

**One predicate here is not about the public at all**, and that is deliberate
rather than drift. `session_type_of()` is ownership plus soft deletion — the
question an *authenticated* mentor's own list asks — and it lives here because
`session_type_is_live()` is built from it. Splitting them across two modules
would put half a rule in each, which is the shape this file exists to prevent;
keeping them adjacent is what makes the difference between the two readable in
one place. The file is therefore better described as *who may see which session
type*, with the public answer being the composed one.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import Select, and_, func, or_, select

from app.infra.db.models.availability import AvailabilityRule, SessionTypeSchedulingWindow
from app.infra.db.models.mentoring import MentorProfile
from app.infra.db.models.sessions import SessionType, SessionTypeBookingConfig
from app.infra.db.models.user import User
from app.infra.db.predicates import (
    LIVE,
    is_live_admin,
    mentor_approved,
    mentor_listed,
    profile_live,
    session_type_live,
)

__all__ = [
    "bookable_mentors",
    "has_live_offering",
    "has_own_windows",
    "has_weekly_hours",
    "live_window",
    "mentor_exists",
    "mentor_is_bookable",
    "mentor_is_live",
    "mentor_is_public",
    "mentor_is_published",
    "mentor_is_visible_to",
    "mentors_where",
    "offerings",
    "session_type_is_live",
    "session_type_of",
    "taking_bookings",
    "weekly_hours",
]


def mentors_where(column: Any, *rule: Any) -> Select[Any]:
    """``column`` of each mentor's profile ``rule`` admits, for an `IN`. Its own
    `users`, never one the statement around it joins: no correlation."""
    return (
        select(column)
        .select_from(MentorProfile)
        .join(User, User.id == MentorProfile.user_id)
        .where(*rule)
        .correlate(None)
    )


def mentor_is_public() -> list[Any]:
    """The mentor may be seen by someone holding no token at all.

    **Both halves, and the pair is not redundant.** `apply_mentor_status` writes
    approval or listing and never both — that separation is deliberate, so one
    event can state one fact — and no CHECK ties them. A `pending` mentor who is
    `listed` is therefore a legal row, and gating on listing alone would publish
    an unvetted mentor to anyone who asked.

    **Two soft deletes, not one, and they are on different tables.** A mentor is
    a `users` row *and* a `mentor_profiles` row, each carrying its own
    `deleted_at`, and nothing ties the pair together — deleting one leaves the
    other untouched and still `approved` and `listed`. Both were found the same
    way, one sweep apart: the profile's by asking what else was on that table,
    the user's by asking the same question about the table beside it.

    **The user clause is a plain comparison, and every caller must join `users`.**
    It was an `EXISTS` first, so that a caller who forgot the join could not
    silently lose the clause — sound reasoning, and incomplete. A correlated
    subquery hides `deleted_at IS NULL` from the planner, and `users` carries
    **partial** indexes predicated on exactly that: `ix_users_slug_live` is unique
    on `slug WHERE deleted_at IS NULL AND slug IS NOT NULL`. With the EXISTS form
    the planner cannot prove the query only wants live rows, so it cannot use the
    index — measured at 20,000 mentors, a slug lookup was a sequential scan
    discarding 19,999 rows, while the same lookup by id rode the primary key.

    So the clause is direct and the join is required. Forgetting it does not lose
    the clause quietly: referencing `User` without joining it produces a cartesian
    product, which SQLAlchemy warns about and which fails any test asserting a row
    count. Loud enough, and it buys back every index on `users`.

    Returned as a list of clauses rather than one `and_(...)` so a caller can
    spread it into `.where(...)` beside its own predicates and read the whole
    condition in one place.
    """
    return [*mentor_exists(), mentor_is_published()]


def mentor_exists() -> list[Any]:
    """Neither the profile nor the account is soft-deleted — see above for why both.

    **Public since the similar-mentors page stopped needing the mentor to be
    live** (owner, 2026-09-29): it resolves any mentor who exists, in any state,
    and this is the one statement of what "exists" means.
    """
    return [profile_live(), LIVE]


def mentor_is_published() -> Any:
    """Approved **and** listed — the half of `mentor_is_public` that a mentor's
    own state decides, as one expression so a `SELECT` can read it as a column
    as well as filter on it."""
    return and_(mentor_approved(), mentor_listed())


def mentor_is_visible_to(viewer: UUID | None) -> list[Any]:
    """`mentor_is_public()`, widened by the mentor themself, and by admins.

    **The owner sees their own profile in every state** — pending, declined,
    unlisted — because a mentor preparing a profile, or wondering why nobody
    books them, needs to see what it says (product rule, 2026-09-27). Nobody
    else is widened: a stranger with a token is scoped exactly as one without.

    **Soft deletion is not waived for the owner.** A deleted profile is gone for
    everyone, and the owner reading it back would be a resurrection by URL.

    **What strangers see is `mentor_is_live()`: approved and listed** (owner,
    2026-09-29, amending #192). Whether they can be booked is `taking_bookings`,
    read beside the row — not a reason to hide it.

    **And a live admin sees every mentor** (Admin PRD Q10, decision 297): the
    review drawer's "View as mentee" opens an applicant's or a paused mentor's
    profile. A live grant, read in the statement (non-negotiable #5); an admin
    gets the public shape, never the owner's fields (`is_owner` stays the
    mentor's alone).

    ``None`` is the anonymous viewer and returns `mentor_is_live()` itself, not
    an equivalent spelling, so the anonymous path cannot drift from it. Every
    caller must join `users`, for the reason `mentor_is_public` gives.
    """
    if viewer is None:
        return mentor_is_live()
    return [
        *mentor_exists(),
        or_(and_(*mentor_is_live()), User.id == viewer, is_live_admin(viewer)),
    ]


def mentor_is_live() -> list[Any]:
    """What a stranger may see: the profile, its reviews, Explore, similar mentors.

    **Approved and listed, whether or not they can be booked** (owner,
    2026-09-29, amending #192). Hiding a session type affects only that type; a
    mentor with none active, or no weekly hours, stays visible and reads
    `taking_bookings: false`. Booking paths never read this — they check the
    offering itself — so widening it opens nothing to booking. The away flow
    this could become is #297; revisiting the rule is #298.
    """
    return mentor_is_public()


def taking_bookings() -> Any:
    """Someone can book this mentor now: visible **and** set up to be booked.

    The one spelling of "live and bookable", as an expression a row can carry as
    a column. It is `taking_bookings` on the profile and the Explore card, the
    gate on `next_available_*` beside it, and the filter in `bookable_mentors()`
    — so the flag, the time and who the job refreshes cannot disagree. A pending
    or unlisted owner who is set up reads `false`: nobody else can book them.
    """
    return and_(*mentor_is_live(), *mentor_is_bookable())


def mentor_is_bookable() -> list[Any]:
    """The mentor is **set up** to be booked — never that they are free.

    Two `EXISTS` clauses: at least one live session type that has a booking
    config, and at least one live availability rule. Both are about setup, and
    the distinction from *availability* is the whole point of this predicate.

    **They fail differently, which is why both are here.** Without a config
    `/slots` returns **404** — there is no duration, so there is no slot, and a
    search result linking to a 404 is worse than no result. Without an
    availability rule `/slots` returns **200 with an empty page**, which is a
    valid state — but rules are *recurring weekly*, so having none does not mean
    "nothing free this week", it means no slot will ever be generated until the
    mentor acts.

    **Service offerings are deliberately not required.** A mentor who has claimed
    none is genuinely bookable; they simply match no service filter and show an
    empty taxonomy on their card. Hiding a working mentor over a missing tag
    would be the wrong trade.

    **`EXISTS`, not joins.** A mentor with three session types and two rules would
    otherwise appear six times — and on a keyset-paged list a duplicate does not
    merely repeat a card, it consumes the page limit and shifts the cursor, so
    rows are lost at the boundary rather than seen twice.

    Written as two clauses rather than one so the exclusions stay separable: D20
    describes a dashboard stat counting the searches a mentor was filtered out
    of, and "you have no hours" and "you have no offering" are different things
    to tell them.
    """
    return [has_live_offering(), has_weekly_hours()]


def _standing(row: Any, since: Any = None) -> Any:
    """``row`` (a table with `is_active` and `deleted_at`) counts: switched on
    and not deleted. With ``since``, a milestone: any row not deleted before
    ``since`` stood at or after it, even if switched off or deleted later.
    The one statement of it, for hours, windows and offerings."""
    if since is None:
        return and_(row.is_active.is_(True), row.deleted_at.is_(None))
    return or_(row.deleted_at.is_(None), row.deleted_at >= since)


def offerings(*, since: Any = None, own: bool = False) -> Select[Any]:
    """The profile's offerings that count, with a booking config, as when each
    stood (`created_at`, `deleted_at`): live, or with ``since`` standing at or
    after it; with ``own``, not the one onboarding created (`is_starter`)."""
    where = [SessionType.mentor_user_id == MentorProfile.user_id, _standing(SessionType, since)]
    if own:
        where.append(SessionType.is_starter.is_(False))
    return (
        select(SessionType.created_at, SessionType.deleted_at)
        .join(
            SessionTypeBookingConfig,
            SessionTypeBookingConfig.session_type_id == SessionType.id,
        )
        .where(*where)
        .correlate(MentorProfile)
    )


def has_live_offering() -> Any:
    """`EXISTS`: at least one active, undeleted offering with a booking config.

    Half of `mentor_is_bookable`, named so a mentor can be told which half they
    are missing (`setup_needed` on their own profile).
    """
    return offerings().exists()


def weekly_hours(*, since: Any = None) -> tuple[Select[Any], Select[Any]]:
    """The profile's weekly hours that count, as when each stood (from, until):
    its own rules, and the windows of its offerings that count (while both
    stood); live, or with ``since`` standing at or after it."""
    general = (
        select(AvailabilityRule.created_at, AvailabilityRule.deleted_at)
        .where(
            AvailabilityRule.mentor_user_id == MentorProfile.user_id,
            _standing(AvailabilityRule, since),
        )
        .correlate(MentorProfile)
    )
    dedicated = (
        select(
            func.greatest(SessionTypeSchedulingWindow.created_at, SessionType.created_at),
            # `least` skips a null: the first of the two deletions, or none.
            func.least(SessionTypeSchedulingWindow.deleted_at, SessionType.deleted_at),
        )
        .join(SessionType, SessionType.id == SessionTypeSchedulingWindow.session_type_id)
        .join(
            SessionTypeBookingConfig,
            SessionTypeBookingConfig.session_type_id == SessionType.id,
        )
        .where(
            SessionType.mentor_user_id == MentorProfile.user_id,
            _standing(SessionType, since),
            _standing(SessionTypeSchedulingWindow, since),
        )
        .correlate(MentorProfile)
    )
    return general, dedicated


def has_weekly_hours() -> Any:
    """Weekly hours the slot grid can use: the mentor's own, or a live offering's.

    The other half of `mentor_is_bookable`, and it must agree with what
    `slot_store` generates slots from: an offering with its own scheduling
    windows is bookable in *those*, whatever the mentor's general hours, so a
    mentor whose only hours are an offering's windows has slots and is live
    (#199). Windows count only on a live offering — one switched off, deleted or
    without a booking config offers nothing.
    """
    general, dedicated = weekly_hours()
    return or_(general.exists(), dedicated.exists())


def live_window() -> list[Any]:
    """A scheduling window that counts: switched on and not deleted (#199).

    The one definition. Slots replace a mentor's hours with an offering's live
    windows, liveness reads them, and the owner's read reports them as
    `uses_own_windows`, so the three cannot disagree about which windows exist.
    """
    return [_standing(SessionTypeSchedulingWindow)]


def has_own_windows(session_type_id: Any) -> Any:
    """`EXISTS`: this offering books into its own windows, not its mentor's hours."""
    return (
        select(SessionTypeSchedulingWindow.id)
        .where(SessionTypeSchedulingWindow.session_type_id == session_type_id, *live_window())
        .exists()
    )


def session_type_of(user_id: Any) -> list[Any]:
    """This mentor's session type, existing — whether or not it is on offer.

    **Ownership and soft deletion, and deliberately not `is_active`.** The two
    clauses here answer *does this row belong to this mentor and still exist*,
    which is a different question from *may somebody book it*. The owner-facing
    list asks the first; every public read asks the second, and gets it by
    composing this with the active check below.

    ``mentor_user_id == user_id`` is not decoration: without it a caller could
    reach any mentor's session type through any mentor's URL, and every field
    returned would describe the wrong one.

    `deleted_at IS NULL` is here rather than typed into each caller because this
    project has now missed that predicate twice — five statements on `users` with
    the fifth forgotten, then four into `profile_store` on `user_awards`. A
    predicate inside SQL is not a symbol any linter can bind, so one expression is
    the only mechanism available.
    """
    return [
        SessionType.mentor_user_id == user_id,
        session_type_live(),
    ]


def session_type_is_live(user_id: UUID) -> list[Any]:
    """This mentor's session type, still on offer.

    `is_active` covers off, closed and hidden — settled decision #90 keeps that
    one flag rather than splitting searchability from access, because a switched
    off session type should be invisible **and** unbookable.

    **Composed rather than given an `include_inactive` flag**, which was the
    obvious way to serve the owner-facing list and is the most dangerous change
    available in that pull request. This predicate decides what is *bookable*:
    `slot_store` and `profile_writer` both spread it, so a mis-defaulted flag
    reaching either one makes a deactivated session type bookable again — silently,
    and one keyword away. A narrower predicate cannot be mis-defaulted, because it
    takes no argument that could carry the mistake.
    """
    return [*session_type_of(user_id), SessionType.is_active.is_(True)]


def bookable_mentors() -> Select[Any]:
    """Every visible mentor who can be booked, by user id.

    `taking_bookings()`, joined to what it reads.
    Shared by the next-free-time job, which refreshes exactly these mentors, and
    the featured pick, which chooses among them — featuring someone who cannot
    be booked is a dead end (#219). A third spelling of the same join is the
    copy that drifts (non-negotiable #8).
    """
    return (
        select(MentorProfile.user_id)
        .join(User, User.id == MentorProfile.user_id)
        .where(taking_bookings())
    )
