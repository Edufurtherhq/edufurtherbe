"""Reading sessions, and the events that record what happened to them.

**Every statement carries the viewer**, in the ``WHERE`` clause rather than in a
check the caller makes afterwards. A hidden row is not a protected row: this
project has already shipped a list endpoint that scoped correctly beside an
action endpoint that reached other owners' rows by id, and that is the failure
this module is shaped to prevent.

``session_events`` has **no party columns of its own** — no ``mentor_id``, no
``mentee_id``. It is reachable only through the session it belongs to, so its
scoping is a *join*, not a predicate on the table itself. That is the one shape
here a reader might not expect, and getting it wrong reads as "scoped" while
returning any session's history to anyone who knows an id.

There is no ``deleted_at`` predicate anywhere, and that is deliberate rather than
an omission. ``sessions`` has no soft delete: a cancelled session is still a
session, still counted, still part of both parties' history (project vocabulary).

**One derived figure travels with a session: the mentee's attendance rate.** It
is here rather than on a mentee endpoint of its own because the question it
answers is asked *on the request card* — a mentor deciding whether to accept —
and a second round trip per card is worse for the same work. The arithmetic
belongs to ``session_stats`` and is imported, not restated.

**Each party's arrival travels with it too**, for the same reason and a second
one: the screen that needs it is the one a participant is sitting on while they
wait, and *"your mentor has not joined yet"* is a different message from *"your
mentor left"*. A client cannot tell those apart from the session alone.

**So does a preview of the intake answers**: how many, and the first, so a
list of bookings can show what each mentee wants to cover without a request
per row. It is one extra query per page, read through the same rows and fold
as ``GET /sessions/{id}/answers`` (``session_answer_rows``).
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import Select, and_, case, func, literal, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.domain.enums import SessionRole, SessionStatus
from app.infra.db import keyset
from app.infra.db.holds import active_hold
from app.infra.db.models.missed_reasons import SessionMissedReason
from app.infra.db.models.sessions import Session, SessionEvent, SessionParticipant, SessionType
from app.infra.db.models.suggestions import SessionSuggestion
from app.infra.db.models.user import User, UserProfile
from app.infra.db.predicates import live
from app.infra.db.qualifications import top_qualification
from app.infra.db.room_stays import in_room
from app.infra.db.session_answer_rows import answer_previews
from app.infra.db.session_stats import (
    MENTEE,
    actor_side,
    attendance_rate,
    attendance_sessions,
    canceller,
    newest_cancellation,
)

__all__ = [
    "EVENT_COLUMNS",
    "MENTEE_USER",
    "MENTOR_USER",
    "PARTY_COLUMNS",
    "cancelled_by",
    "get_session",
    "is_a_party",
    "legacy_session_id",
    "list_session_events",
    "list_sessions",
    "party_attendance",
    "with_parties",
    "with_people",
]


def cancelled_by(*, admin: bool = False) -> Any:
    """The party who cancelled, from the newest `cancelled` event, by the rule
    the dashboard counts with (`canceller`); `NULL` for anybody else and for
    any other status. ``admin`` names the rest too, for the admin Sessions page
    (`actor_side`, decision 388): `admin`, `system`, and `NULL` only for a
    person nobody recorded. The status is required too, so a row contradicting its
    own event is read by the column it is about (decision 101). The credit log
    reads it too, to say who a refunded cancellation was by (decision 299). Correlated
    rather than joined, so a page is not multiplied; served by
    `ix_session_events_session`."""
    who = (
        actor_side(SessionEvent.actor_id, SessionEvent.actor_type)
        if admin
        else canceller(SessionEvent.actor_id, SessionEvent.actor_type, other=None)
    )
    newest = newest_cancellation(who).scalar_subquery()
    return case((Session.status == SessionStatus.CANCELLED, newest), else_=None).label(
        "cancelled_by"
    )


#: What both parties may read about a session. `created_by` is absent — it is
#: null on every migrated row and is an internal attribution rather than
#: something either party needs.
_SESSION_COLUMNS = (
    Session.id,
    Session.mentor_id,
    Session.mentee_id,
    Session.session_type_id,
    # The offering's **current** name, whatever its state (#185): retiring an
    # offering does not change what an old session was about.
    SessionType.name.label("session_type_name"),
    Session.status,
    Session.starts_at,
    Session.duration_minutes,
    Session.topic,
    Session.booking_message,
    Session.meeting_provider,
    Session.meeting_url,
    # Whether entry trouble can apply (decision 392): a Daily room, and not
    # yet moved to Meet. The room's name is read, never returned.
    Session.external_room_id,
    Session.moved_to_meet_at,
    Session.respond_by,
    Session.reminder_sent_at,
    Session.created_at,
    cancelled_by(),
    # **The mentee's reliability, on the row where a mentor decides.**
    #
    # Correlated on `Session.mentee_id` rather than fetched per row, so a page
    # of sessions is still one statement. `session_stats` owns the arithmetic
    # and the side is passed in — the mentor's public rate is the same function
    # with `MENTOR`, and pooling the two would let a diligent mentee's record
    # flatter an unreliable mentor.
    #
    # Returned to **both** parties. It is the mentee's own data, and a mentor
    # about to accept a request is precisely who it is for. There is no matching
    # mentor rate here: that one is already on the public profile, and adding a
    # second copy scoped differently is how a number acquires two definitions.
    attendance_rate(Session.mentee_id, MENTEE).label("mentee_attendance_rate"),
    # Its denominator, from the same base: the "(12 sessions)" beside it.
    attendance_sessions(Session.mentee_id, MENTEE).label("mentee_attendance_sessions"),
    # **Another time the mentor offered** when ending this session (#339). Its
    # status is read from `holds.active_hold`, the rule the grid and booking
    # obey, so "active" here is exactly "still held" there.
    SessionSuggestion.id.label("suggestion_id"),
    SessionSuggestion.starts_at.label("suggestion_starts_at"),
    SessionSuggestion.duration_minutes.label("suggestion_duration_minutes"),
    SessionSuggestion.held_until.label("suggestion_held_until"),
    SessionSuggestion.accepted_session_id.label("suggestion_booked_session_id"),
    case(
        (SessionSuggestion.accepted_session_id.is_not(None), literal("booked")),
        (and_(*active_hold(func.now())), literal("active")),
        else_=literal("expired"),
    ).label("suggestion_status"),
)

#: The two people, aliased per side so one statement can join `users` twice.
#:
#: **`users` is joined INNER and `user_profiles` OUTER, and the asymmetry is the
#: point.** `sessions.mentor_id` is `NOT NULL` with a foreign key, so the user row
#: is guaranteed to exist and an outer join there would be a guard nothing can
#: reach — the shape this repository has already recorded as untestable. Nothing
#: guarantees a `user_profiles` row: a user who never filled in a profile has
#: none, and an inner join would make their sessions vanish from *both* parties'
#: lists, which is a data-loss-shaped bug wearing a display bug's clothes.
#:
#: **A party who deleted their account keeps their place and loses their name**
#: (owner, 2026-09-29; settled decision #93, amended). The session is still the
#: authorization — both parties keep reading it — but the people are joined
#: through `live()`, *outer*, exactly as `with_author` joins a review's author:
#: the row stays, its ids stay, and the leaver's name and avatar come back null
#: with `{side}_deleted` saying why. Before this, a review's session link named
#: a reviewer who had deleted their account (#285's review).
MENTOR_USER = aliased(User, name="mentor_user")
MENTEE_USER = aliased(User, name="mentee_user")
MENTOR_PROFILE = aliased(UserProfile, name="mentor_profile")
MENTEE_PROFILE = aliased(UserProfile, name="mentee_profile")
MENTOR_QUALIFICATION = top_qualification(MENTOR_USER.id, name="mentor_qualification")
MENTEE_QUALIFICATION = top_qualification(MENTEE_USER.id, name="mentee_qualification")

#: Each party's attendance, correlated per side.
#:
#: **Correlated subqueries rather than two more joins**, and the reason is the
#: page. `list_sessions` is keyset-paged, and a join to `session_participants`
#: would multiply rows before the limit is applied — which on a paged list does
#: not merely repeat a card, it consumes the page and shifts the cursor, so rows
#: are lost at the boundary rather than seen twice. `mentor_is_bookable` records
#: the same trap from the other direction.
#:
#: A session with no participant row for a side reports `null` and `pending`,
#: which is what two of the 105 dev bookings look like — and the honest answer,
#: since a missing row is not an arrival.


def party_attendance(side: Any, column: Any, label: str) -> Any:
    """One column of ``side``'s participant row, correlated on the session, so
    a page is not multiplied."""
    return (
        select(column)
        .where(
            SessionParticipant.session_id == Session.id,
            SessionParticipant.user_id == side,
        )
        .correlate(Session)
        .scalar_subquery()
        .label(label)
    )


PARTY_COLUMNS = (
    # `mentor_id` is NOT NULL with a foreign key, so the only way the outer
    # join finds no user is `live()` refusing one.
    MENTOR_USER.id.is_(None).label("mentor_deleted"),
    MENTEE_USER.id.is_(None).label("mentee_deleted"),
    MENTOR_USER.first_name.label("mentor_first_name"),
    MENTOR_USER.last_name.label("mentor_last_name"),
    MENTOR_PROFILE.avatar_url.label("mentor_avatar_url"),
    MENTOR_PROFILE.avatar_focus_x.label("mentor_avatar_focus_x"),
    MENTOR_PROFILE.avatar_focus_y.label("mentor_avatar_focus_y"),
    MENTOR_PROFILE.cover_color.label("mentor_cover_color"),
    MENTOR_PROFILE.cover_art.label("mentor_cover_art"),
    # Through the same `live()` join as the name, so a party who left takes
    # their zone with them.
    MENTOR_USER.timezone.label("mentor_timezone"),
    MENTEE_USER.first_name.label("mentee_first_name"),
    MENTEE_USER.last_name.label("mentee_last_name"),
    MENTEE_PROFILE.avatar_url.label("mentee_avatar_url"),
    MENTEE_PROFILE.avatar_focus_x.label("mentee_avatar_focus_x"),
    MENTEE_PROFILE.avatar_focus_y.label("mentee_avatar_focus_y"),
    MENTEE_PROFILE.cover_color.label("mentee_cover_color"),
    MENTEE_PROFILE.cover_art.label("mentee_cover_art"),
    MENTEE_USER.timezone.label("mentee_timezone"),
    # Each party's top qualification, the pending card's "BSc Student at
    # FUTA". Correlated on the **live** alias, so a party who left loses it
    # with their name.
    MENTOR_QUALIFICATION.c.degree.label("mentor_degree"),
    MENTOR_QUALIFICATION.c.institution.label("mentor_institution"),
    MENTEE_QUALIFICATION.c.degree.label("mentee_degree"),
    MENTEE_QUALIFICATION.c.institution.label("mentee_institution"),
    party_attendance(Session.mentor_id, SessionParticipant.joined_at, "mentor_joined_at"),
    party_attendance(Session.mentor_id, SessionParticipant.in_room_at, "mentor_in_room_at"),
    party_attendance(
        Session.mentor_id, SessionParticipant.attendance_status, "mentor_attendance_status"
    ),
    party_attendance(Session.mentee_id, SessionParticipant.joined_at, "mentee_joined_at"),
    party_attendance(Session.mentee_id, SessionParticipant.in_room_at, "mentee_in_room_at"),
    party_attendance(
        Session.mentee_id, SessionParticipant.attendance_status, "mentee_attendance_status"
    ),
    # Presses Daily has not answered (decision 392), for `entry_trouble`.
    party_attendance(Session.mentor_id, SessionParticipant.entry_attempts, "mentor_entry_attempts"),
    party_attendance(
        Session.mentor_id, SessionParticipant.entry_pending_since, "mentor_entry_pending_since"
    ),
    party_attendance(Session.mentee_id, SessionParticipant.entry_attempts, "mentee_entry_attempts"),
    party_attendance(
        Session.mentee_id, SessionParticipant.entry_pending_since, "mentee_entry_pending_since"
    ),
    # What the call page reported (decision 393), for `entry_trouble` too.
    party_attendance(
        Session.mentor_id, SessionParticipant.call_trouble_type, "mentor_call_trouble"
    ),
    party_attendance(
        Session.mentee_id, SessionParticipant.call_trouble_type, "mentee_call_trouble"
    ),
    # Who is in the Daily room now (#394), an `EXISTS` per side for the same
    # reason as attendance: a join would multiply the page's rows.
    in_room(Session.mentor_id, "mentor_in_room", party_left=MENTOR_USER.id.is_(None)),
    in_room(Session.mentee_id, "mentee_in_room", party_left=MENTEE_USER.id.is_(None)),
)


def with_people(statement: Select[Any]) -> Select[Any]:
    """Both people joined to a session query, as `MENTOR_USER` and
    `MENTEE_USER`, outer and through `live()`: the joins `with_parties` starts
    from, alone for a read that needs only who the people are (the admin
    Sessions counts search them, decision 388). Many-to-one on the primary key,
    so no row is gained."""
    return (
        statement.select_from(Session)
        .outerjoin(MENTOR_USER, and_(MENTOR_USER.id == Session.mentor_id, live(MENTOR_USER)))
        .outerjoin(MENTEE_USER, and_(MENTEE_USER.id == Session.mentee_id, live(MENTEE_USER)))
    )


def with_parties(statement: Select[Any]) -> Select[Any]:
    """Attach both people to a session query.

    Written once and applied by both readers, so a client cannot get a named
    mentor from the list and a bare id from the detail. Every join is many-to-one
    on a primary key or a unique `user_id`, so no statement gains a row — which
    matters because the list is keyset-paged and a duplicate would corrupt the
    page rather than merely repeat a name.

    **Outer, through `live()`**, so a deleted party's session is still listed
    and only their identity goes. The profile is keyed on the *joined* user,
    not on the session's id column: keyed on the session, the avatar of someone
    who left would still come back beside their nulled name.
    """
    return (
        with_people(statement)
        .outerjoin(MENTOR_PROFILE, MENTOR_PROFILE.user_id == MENTOR_USER.id)
        .outerjoin(MENTEE_PROFILE, MENTEE_PROFILE.user_id == MENTEE_USER.id)
        # One row each by construction (`limit 1`), so a page is not multiplied.
        .outerjoin(MENTOR_QUALIFICATION, true())
        .outerjoin(MENTEE_QUALIFICATION, true())
        # On its primary key and unfiltered, so no row is gained or lost.
        .outerjoin(SessionType, SessionType.id == Session.session_type_id)
        # Unique on `session_id`, so at most one row joins and the page holds.
        .outerjoin(SessionSuggestion, SessionSuggestion.session_id == Session.id)
    )


EVENT_COLUMNS = (
    SessionEvent.id,
    SessionEvent.from_status,
    SessionEvent.to_status,
    SessionEvent.actor_id,
    SessionEvent.actor_type,
    SessionEvent.reason_code,
    SessionEvent.reason_text,
    SessionEvent.created_at,
)


def _missed_reason_sent(viewer_id: UUID) -> Any:
    """Whether **the viewer** has said why they missed this session.

    The viewer, never the user a list is about: an admin listing somebody's
    sessions reads their own `false`, and the other party never learns that a
    reason exists. Served by the unique `(session_id, user_id)` pair.
    """
    return (
        select(SessionMissedReason.id)
        .where(
            SessionMissedReason.session_id == Session.id,
            SessionMissedReason.user_id == viewer_id,
        )
        .correlate(Session)
        .exists()
        .label("missed_reason_sent")
    )


def _viewer_email(viewer_id: UUID) -> Any:
    """**The viewer's own** stored address when they are a party, else null.

    For `SessionRead.meet_invite_email` (decision 357), which turns it into the
    address the invite went to. Read from the party joins the statement already
    has, so it costs no query; an admin listing somebody's sessions is no party
    and reads null, and neither party ever reads the other's.
    """
    return case(
        (Session.mentee_id == viewer_id, MENTEE_USER.email),
        (Session.mentor_id == viewer_id, MENTOR_USER.email),
        else_=None,
    ).label("viewer_email")


def is_a_party(viewer_id: UUID) -> Any:
    """The predicate every read here is scoped by.

    Written once and reused rather than retyped into three statements — the
    shape non-negotiable #8 exists for, and the one this repository got wrong
    with ``deleted_at IS NULL`` in five places.
    """
    return or_(Session.mentor_id == viewer_id, Session.mentee_id == viewer_id)


#: The sides a session list can be narrowed to, and the column that says so.
#: Exhaustive on purpose: `SessionRole` has `observer` too, which no session
#: column holds, so it is not a side a list can ask for.
_SIDES = {SessionRole.MENTOR: Session.mentor_id, SessionRole.MENTEE: Session.mentee_id}


def _on_side(viewer_id: UUID, side: SessionRole) -> Any:
    """Sessions where the viewer is on ``side``: mentoring or being mentored.

    A narrower form of :func:`is_a_party`, used **instead of** it when a side is
    asked for, so the read stays scoped to the viewer in the query and the
    planner sees one column rather than an `OR`. Any role but the two is a
    `KeyError`, never a silent fall-through.
    """
    return _SIDES[side] == viewer_id


async def list_sessions(
    session: AsyncSession,
    user_id: UUID,
    *,
    viewer_id: UUID,
    limit: int,
    cursor: tuple[str, UUID] | None = None,
    starts_from: dt.datetime | None = None,
    starts_before: dt.datetime | None = None,
    statuses: Sequence[str] = (),
    ascending: bool = False,
    side: SessionRole | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Every session one user is a party to, newest first unless ``ascending``.

    **Optionally narrowed** to sessions starting in ``[starts_from,
    starts_before)`` and to some statuses — the month view's booked days. The
    filters sit in the same statement the cursor pages, so a page is a page of
    the filtered list. With live statuses the partial per-party indexes serve
    the filter; a range over every status walks ``ix_sessions_starts_at``,
    which is the unfiltered list's own plan.

    **Optionally narrowed to one side** (``side``): the sessions they mentor or
    the ones they booked, as a filter in the paged statement so ``limit``
    counts only matching rows.

    ``missed_reason_sent`` is the **viewer**'s (``viewer_id``), who differs
    from ``user_id`` when an admin reads somebody's list.

    **Either party, in one list** otherwise. A user may be a mentor and a mentee — dual
    roles are free by design, since authorization is profile existence rather
    than a role column — and "my sessions" means the sessions I am in. The row
    carries both ``mentor_id`` and ``mentee_id``, so a client can tell which
    side the user was on without asking again.

    **Measured before being written this way.** The obvious worry is that
    ``mentor_id = :u OR mentee_id = :u`` uses neither of the per-party indexes.
    It does: at 20,000 sessions PostgreSQL walks ``ix_sessions_starts_at`` for
    the ordered page and combines the two partial indexes with a ``BitmapOr``
    when the status filter applies. No sequential scan, and the either-party
    query measured *faster* than the single-party one because both stop at the
    limit and the union needs no separate sort.

    Newest first: this list includes cancelled and completed sessions, which is
    most of the history, and a paged list of mostly-past rows reads that way.
    ``ascending`` is for an Upcoming view, where the next session must lead page
    one rather than end the last; the cursor flips with it.
    """
    keys = (Session.starts_at, Session.id)
    statement = (
        with_parties(
            select(
                *_SESSION_COLUMNS,
                *PARTY_COLUMNS,
                _missed_reason_sent(viewer_id),
                _viewer_email(viewer_id),
            )
        )
        .where(_on_side(user_id, side) if side is not None else is_a_party(user_id))
        .order_by(*(k.asc() if ascending else k.desc() for k in keys))
    )
    if starts_from is not None:
        statement = statement.where(Session.starts_at >= starts_from)
    if starts_before is not None:
        statement = statement.where(Session.starts_at < starts_before)
    if statuses:
        statement = statement.where(Session.status.in_(list(statuses)))
    if cursor is not None:
        statement = statement.where(
            keyset.after(Session.starts_at, Session.id, cursor, ascending=ascending)
        )

    # One more than asked for: if it comes back there is a next page. Cheaper
    # and more honest than a second COUNT, which can disagree with the page it
    # claims to describe.
    rows = [dict(r) for r in (await session.execute(statement.limit(limit + 1))).mappings()]
    page = rows[:limit]
    await _with_answer_previews(session, page, is_a_party(user_id))
    return page, len(rows) > limit


async def get_session(
    session: AsyncSession, session_id: UUID, viewer_id: UUID
) -> dict[str, Any] | None:
    """One session, scoped to the people in it.

    The viewer is part of the query, not a comparison the caller makes on the
    row it got back. ``None`` means "no such session **or** not yours", and the
    route turns both into the same 404 — distinguishing them tells anyone who
    can enumerate ids which sessions exist.
    """
    result = await session.execute(
        with_parties(
            select(
                *_SESSION_COLUMNS,
                *PARTY_COLUMNS,
                _missed_reason_sent(viewer_id),
                _viewer_email(viewer_id),
            )
        ).where(Session.id == session_id, is_a_party(viewer_id))
    )
    row = result.mappings().one_or_none()
    if row is None:
        return None
    found = dict(row)
    await _with_answer_previews(session, [found], is_a_party(viewer_id))
    return found


async def legacy_session_id(session: AsyncSession, legacy_id: str, viewer_id: UUID) -> UUID | None:
    """The session a legacy room link names, for one of its two people.

    Scoped by `is_a_party` like `get_session`: ``None`` is "no such session
    **or** not yours", so the route's 404 never says a session exists.
    """
    return (
        await session.execute(
            select(Session.id).where(Session.legacy_bubble_id == legacy_id, is_a_party(viewer_id))
        )
    ).scalar_one_or_none()


async def _with_answer_previews(
    session: AsyncSession, rows: list[dict[str, Any]], scope: Any
) -> None:
    """Each row's answer preview, in **one** query for the whole page.

    ``scope`` is the party predicate the rows were read with, repeated in the
    preview's own statement rather than trusted from the ids. A session with no
    answers gets ``None``.
    """
    previews = await answer_previews(session, [row["id"] for row in rows], scope)
    for row in rows:
        row["answers_preview"] = previews.get(row["id"])


async def list_session_events(
    session: AsyncSession, session_id: UUID, viewer_id: UUID
) -> list[dict[str, Any]] | None:
    """One session's history, oldest first, scoped by its session's parties.

    ``session_events`` carries no party of its own, so filtering on
    ``session_id`` alone would return any session's history to anyone holding an
    id — scoped-looking and wide open.

    **The ownership query below is the control, and it is the only one.** An
    earlier version also repeated the viewer predicate inside a join, and a
    mutation batch showed that predicate was unreachable: the check returns
    first, so no test could tell it from its absence. Two mechanisms for one rule
    is what this repository has been burned by, and the docstring then said "the
    join is the authorization" — which had stopped being true one line above it.

    Returning ``None`` rather than ``[]`` is load-bearing and is why the check
    cannot simply be folded into the query: an empty list says "this session
    exists and has no history", which is a different claim and leaks the
    session's existence.
    """
    owned = await session.execute(
        select(Session.id).where(Session.id == session_id, is_a_party(viewer_id))
    )
    if owned.scalar_one_or_none() is None:
        return None

    result = await session.execute(
        select(*EVENT_COLUMNS)
        .where(SessionEvent.session_id == session_id)
        .order_by(SessionEvent.created_at, SessionEvent.id)
    )
    return [dict(row) for row in result.mappings()]
