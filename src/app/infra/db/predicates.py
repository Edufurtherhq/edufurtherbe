"""Row-visibility predicates, defined once and imported by every store.

``LIVE`` began in ``provisioning_store.py`` as a single expression object, put
there after the same rule had been hand-typed into five statements and missed on
the fifth — the ``UPDATE``, so a user soft-deleted mid-run would have been handed
a live Supabase account.

This module exists because a second store now needs it, which is exactly the
extract-on-the-second-occurrence case non-negotiable #8 names. Every statement
that reads or writes an existing ``users`` row composes ``LIVE``; the parity test
in ``tests/unit/test_predicates.py`` walks each store's declared statements and
fails any that omits it.
"""

from __future__ import annotations

from typing import Any, Protocol

from sqlalchemy import ColumnElement, and_, exists, func, not_, or_, select, true
from sqlalchemy.orm import aliased

from app.domain.attendance import PRESENCE_REPORTING
from app.domain.enums import ApprovalStatus, ListingStatus, PrimaryRole, SignupSource
from app.infra.db.catalogue_store import LIKE_ESCAPE, escape_like
from app.infra.db.models.admin import AdminUser
from app.infra.db.models.education import EducationEntry
from app.infra.db.models.mentoring import MenteeGoal, MentorProfile
from app.infra.db.models.sessions import Session, SessionType
from app.infra.db.models.user import User, UserOnboarding


def session_ends() -> Any:
    """When a session is over, in SQL: the upper bound of ``session_window()``,
    the function the double-booking constraint uses, so "when a session ends"
    has one definition. Read by the calendar retries, the offering retirement,
    met-mentors and measured minutes."""
    return func.upper(func.session_window(Session.starts_at, Session.duration_minutes))


def user_local(at: Any) -> ColumnElement[Any]:
    """``at`` on the wall clock of the user's own zone (naive), in SQL: the one
    way "their today" and "their morning" are read. Needs `User`."""
    return func.timezone(User.timezone, at)


def moved_on(session: Any = Session) -> Any:
    """A later session was moved from ``session`` (`Session` or an alias): a
    move ended it, and the session the move made carries the booking on. The
    one test of "superseded by a move", read by the analytics backfill (whose
    ending was the move's) and the admin Sessions page, which lists each move
    chain once, as its latest session (decision 388). Served by the foreign
    key's own lookups at this size; only a move writes
    `rescheduled_from_session_id`."""
    successor = aliased(Session)
    return select(successor.id).where(successor.rescheduled_from_session_id == session.id).exists()


def presence_decides_sql() -> Any:
    """:func:`app.domain.attendance.presence_decides` in SQL, held to it by a
    test: a venue that reports presence, and a room that exists. Here rather
    than in the attendance writer so the session read can use it too (#394)."""
    return and_(
        Session.meeting_provider.in_([str(p) for p in PRESENCE_REPORTING]),
        Session.external_room_id.is_not(None),
    )


#: The domain of the address a purged account is left with (`account_purge`):
#: reserved, it never resolves (RFC 2606), so it reaches nobody.
ERASED_DOMAIN = "deleted.invalid"


def erased(user: Any) -> Any:
    """A purged account, its address the tombstone: soft-deleted is not enough.
    ``user`` is `User` or an alias."""
    return user.email.endswith(f"@{ERASED_DOMAIN}")


def live(user: Any) -> Any:
    """``LIVE`` for an aliased ``users`` — a statement joining two people.

    One definition: ``LIVE`` below is this applied to ``User`` itself, so the
    rule cannot mean one thing for the mentor alias and another everywhere else.
    """
    return user.deleted_at.is_(None)


def purge_passed(now: Any, user: Any = None) -> Any:
    """**The one boundary** between restorable and purgeable: purge on or after
    the date, restore strictly before it. Both read this, so no instant is
    both. ``user`` is `User` or an alias; ``now`` a datetime or ``func.now()``."""
    return (user if user is not None else User).deletion_purge_at <= now


def restorable(now: Any, user: Any = None) -> list[Any]:
    """A self-deleted account still inside its window: it may come back, so
    its email and handle stay its own (account restore, new handles)."""
    u = user if user is not None else User
    return [u.deleted_at.is_not(None), u.deletion_purge_at.is_not(None), not_(purge_passed(now, u))]


def migrated(user: Any) -> Any:
    """``user`` (`User` or an alias) came from the old platform: **the one
    statement of it**, read by `/me`'s `is_migrated`, the acquisition write
    and PostHog's person properties (decision 340)."""
    return user.signup_source == SignupSource.MIGRATED


#: "This user still exists." An expression object rather than a string, so a
#: statement that omits it is missing a *name* — something a reader and a test
#: can both see — rather than missing a substring nobody notices.
LIVE = live(User)


def live_grant() -> Any:
    """An admin grant that still stands: not revoked. The one statement of it,
    read by the deciding-admins lookup and `is_live_admin`; the
    `/me` lookup in `api/deps/core.CURRENT_USER` is raw SQL and spells the same
    `revoked_at IS NULL` (pinned by a test in `test_admin_mentors.py`), as does
    the database's `internal_account()` behind `users.is_internal` (pinned by
    `test_internal_accounts.py`)."""
    return AdminUser.revoked_at.is_(None)


def profile_live() -> Any:
    """A mentor profile that is not soft-deleted: **the one statement of it**.
    Every read and write of a mentor's profile composes this or `own_profile`."""
    return MentorProfile.deleted_at.is_(None)


def own_profile(user_id: Any) -> list[Any]:
    """``user_id``'s own live mentor profile (`profile_live`): the object-level
    scope, in the query, of every read and write of one mentor's profile."""
    return [MentorProfile.user_id == user_id, profile_live()]


def session_type_live() -> Any:
    """A session type that is not deleted, hidden and scheduled ones included:
    **the one statement of it**. `public_visibility.session_type_of` adds the
    owner; the deletion sweep and the default-form adoption read it alone."""
    return SessionType.deleted_at.is_(None)


def education_live() -> Any:
    """An education entry that is not soft-deleted: **the one statement of it**."""
    return EducationEntry.deleted_at.is_(None)


def education_of(user_id: Any) -> list[Any]:
    """``user_id``'s live education entries (`education_live`). ``user_id`` is
    an id or a column of the outer query, such as `MentorProfile.user_id`."""
    return [EducationEntry.user_id == user_id, education_live()]


def has_mentor_profile(user_id: Any) -> Any:
    """Whether `user_id` has a mentor profile at all, soft-deleted or not: the
    fact `finishes_as_mentee` reads, so onboarding and the bio draft agree."""
    return exists().where(MentorProfile.user_id == user_id)


def onboarding_finished() -> Any:
    """**The one statement of finished onboarding**: ``completed_at`` is set
    (decision 261), whatever today's bar would ask of a migrated member. `/me`,
    the booking gate, credits and the Emailit audiences all read it."""
    return UserOnboarding.completed_at.is_not(None)


def onboarded(user_id: Any) -> Any:
    """`user_id` finished onboarding (`onboarding_finished`), as an ``EXISTS``."""
    return exists().where(UserOnboarding.user_id == user_id, onboarding_finished())


def has_mentee_goal(user_id: Any) -> Any:
    """`user_id` has a mentee goal: what makes somebody a mentee (package D2)."""
    return exists().where(MenteeGoal.user_id == user_id)


def has_primary_role(role: PrimaryRole) -> Any:
    """The account's `primary_role` is ``role``: the one statement of it. A
    dashboard split, never an authorization check (`PrimaryRole`)."""
    return User.primary_role == role


def application_submitted() -> Any:
    """The mentor submitted their application: the one statement of it."""
    return MentorProfile.submitted_at.is_not(None)


def application_in_review() -> list[Any]:
    """A mentor application submitted and awaiting a decision, on a live profile.

    The one definition: the admin queue lists these, and they keep a help area
    as an approved mentor does (decisions 271, 296).
    """
    return [
        MentorProfile.approval_status == ApprovalStatus.PENDING,
        application_submitted(),
        profile_live(),
    ]


def mentor_approved() -> Any:
    """The mentor was approved, listed or not: the one statement of it, as an
    expression so a `SELECT` can read it as a column too."""
    return MentorProfile.approval_status == ApprovalStatus.APPROVED


def mentor_listed() -> Any:
    """The mentor is listed, approved or not: the one statement of it."""
    return MentorProfile.listing_status == ListingStatus.LISTED


def application_approved() -> list[Any]:
    """An approved mentor, on a live profile, listed or not."""
    return [mentor_approved(), profile_live()]


def mentor_paused() -> list[Any]:
    """**The one statement of a paused mentor**: approved, on a live profile,
    and unlisted, whether they paused themselves or an admin did. The admin
    Paused tab lists these (decision 297), and a chat with one is read only
    (decision 301)."""
    return [*application_approved(), MentorProfile.listing_status == ListingStatus.UNLISTED]


def name_like(user: Any, term: str) -> Any:
    """``term`` anywhere in ``user``'s full name, ignoring case, with `LIKE`
    wildcards escaped: the one name match the admin searches and the people
    picker share. The full name covers the first and last names on their own."""
    pattern = "%" + escape_like(term) + "%"
    return func.concat_ws(" ", user.first_name, user.last_name).ilike(pattern, escape=LIKE_ESCAPE)


def person_like(user: Any, term: str) -> Any:
    """``term`` in ``user``'s name (`name_like`) or email, ignoring case, with
    `LIKE` wildcards escaped: the one "find a person" match every admin search
    shares (mentors, mentees, the user picker)."""
    pattern = "%" + escape_like(term) + "%"
    return or_(name_like(user, term), user.email.ilike(pattern, escape=LIKE_ESCAPE))


def is_live_admin(user_id: Any) -> Any:
    """``user_id`` holds a grant that still stands (`live_grant`), of any role:
    an admin, whom the public widening admits, the user picker never lists and
    a preview never shows (decision 309)."""
    return exists().where(AdminUser.user_id == user_id, live_grant())


def application_declined() -> list[Any]:
    """A mentor application that was declined, on a live profile: its booking
    setup is locked (owner, 2026-10-20)."""
    return [
        MentorProfile.approval_status == ApprovalStatus.DECLINED,
        profile_live(),
    ]


def blank(column: Any) -> Any:
    """Null, empty or only whitespace: the one definition of an unwritten text
    field (the bio draft and the mentor application both read it)."""
    return func.coalesce(func.btrim(column), "") == ""


class Bounds(Protocol):
    """A window's two edges: instants (`Window`) or columns of a statement,
    such as the monthly series' `VALUES` list of months (decision 247)."""

    @property
    def since(self) -> Any: ...

    @property
    def until(self) -> Any: ...


def during(column: Any, window: Bounds | None) -> Any:
    """``column`` inside a half-open ``[since, until)`` window, or no condition
    at all for ``None`` (all time).

    One statement of the boundary, so the session figures and the review
    figures of one dashboard window, and every month of the series, cannot
    disagree about which edge is in.
    """
    if window is None:
        return true()
    return and_(column >= window.since, column < window.until)
