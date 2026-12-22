"""Writing the five session tables, idempotently, in one transaction.

Order is a dependency, not a preference: ``session_types`` before the sessions
that reference them, sessions before the participants and events that hang off
them. Two id maps are read back **from the database** rather than counted from
the plan — a loader that reports what it meant to write cannot report what
landed.

FIVE TABLES, FOUR IDEMPOTENCY KEYS AND ONE DELETE
=================================================
The ETL's recovery plan is a re-run, so every write here has to survive one.

===========================  ===============================================
``sessions``                 ``ON CONFLICT (legacy_bubble_id)``
``session_types``            ``ON CONFLICT (mentor_user_id, name) WHERE …``
``session_type_booking_…``   ``ON CONFLICT (session_type_id)``
``session_participants``     ``ON CONFLICT (session_id, user_id)``
``session_events``           **deleted and rewritten** — it has no key
``session_type_questions``   written only on a type that never had one
===========================  ===============================================

``session_events`` carries no ``legacy_bubble_id``: it is derived from columns
of ``SessionBooking`` rather than from a Thing of its own, which settled decision
#27 says anchors on the parent instead. The parent alone is not unique — a
session has two events — so the loader deletes the events **of the sessions in
this plan** and writes them again.

**The table is declared append-only and this deletes from it.** That is not a
contradiction: "revoke UPDATE/DELETE from the application role" is a statement
about the application, and the ETL is not the application. Rewriting a migrated
row's history during a migration is the migration doing its job; doing it
afterwards would not be. The delete is scoped to the plan, so an event belonging
to any other session is untouched.

**The ``ON CONFLICT`` for session types must repeat the index predicate.**
``WHERE deleted_at IS NULL`` is not decoration — omitting it raises
``InvalidColumnReferenceError`` rather than falling back to another index.

WHY ONLY ``sessions`` HOLDS THE TRIGGER OFF
===========================================
``trg_set_updated_at`` is a ``BEFORE UPDATE`` trigger, so it only bites on the
second run — which is the normal path here. But only ``sessions`` carries
timestamps from Bubble. Types, configs, participants and events are **derived**:
they have no source row, so ``now()`` is the honest value and holding the trigger
off for them would be copying M3's shape without its reason.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.domain.enums import MeetingProvider
from app.domain.transform.sessions import GENERAL_MENTORSHIP, SessionPlan
from app.infra.db.default_form import give_default_form
from app.infra.db.triggers import timestamps_from_source_across
from app.infra.etl.satellites import known_user

__all__ = ["SessionLoader"]

#: Resolves a Bubble id to a `users.id`, raising rather than returning None.
#: Named so the three private loaders take a function rather than `object` and an
#: `assert callable`, which is a type hole wearing a runtime check.
UserResolver = Callable[[str, str], UUID]

#: Only this one carries Bubble's timestamps. See the module docstring.
STAMPED_TABLES = ("sessions",)

# The type an earlier load made, under its name then or now. Decision 367
# renamed the default, so a reload matching on the new name alone would make
# a second offering and move every migrated session onto it. The current name
# wins when both exist.
FIND_LOADED_TYPE = """
SELECT id, name FROM session_types
WHERE mentor_user_id = :mentor_user_id AND deleted_at IS NULL AND name = ANY(:names)
ORDER BY name = :name DESC
LIMIT 1
"""

# `DO UPDATE` rather than `DO NOTHING`, because `RETURNING id` yields no row on a
# conflict that did nothing — and the id is what the next table needs.
UPSERT_SESSION_TYPE = """
INSERT INTO session_types (mentor_user_id, name)
VALUES (:mentor_user_id, :name)
ON CONFLICT (mentor_user_id, name) WHERE deleted_at IS NULL
DO UPDATE SET name = EXCLUDED.name
RETURNING id
"""

# The mentor's conferencing option for this provider, created on first sight.
#
# `custom` never reaches here: `mentor_conferencing_options` requires a URL for it
# and the legacy export carries none — `mentor_profiles.custom_meeting_url` was
# removed as a removal rather than a move, because nothing had ever written it.
# The transform leaves those mentors, and those who never chose, on the platform
# default with no option at all (`a7c4e2d91f3b` removed the `google_meet` rows
# older loads created for them).
#
# **Default only while the mentor has none.** A default they chose through
# `/me/conferencing` stays theirs, and claiming a second would trip the
# one-default index and abort the load. An existing row keeps its `source`, and
# is promoted only when no default exists, so the unpinned offering resolves to
# the mentor's venue rather than the platform fallback.
UPSERT_CONFERENCING_OPTION = """
INSERT INTO mentor_conferencing_options (user_id, provider, is_default, source)
SELECT :user_id, :provider,
       NOT EXISTS (
           SELECT 1 FROM mentor_conferencing_options d
            WHERE d.user_id = :user_id AND d.is_default
       ),
       'import'
ON CONFLICT (user_id, provider) DO UPDATE SET is_default = true
 WHERE NOT EXISTS (
       SELECT 1 FROM mentor_conferencing_options d
        WHERE d.user_id = EXCLUDED.user_id AND d.is_default
 )
"""

# `meeting_venue` is gone from this table. It used to be selected off
# `mentor_profiles`, then passed in; the venue is now the mentor's default
# option, which the offering follows.
#
# **`requires_booking_confirmation` is deliberately not written here.** It went
# back to `mentor_profiles`, the profile load writes it, and on this table null
# now means *inherit from the mentor*. A migrated offering must be left
# inheriting: writing the mentor's own value into it would make every migrated
# offering a permanent override that merely happens to agree, and the mentor's
# toggle would then change nothing — which is the defect this reversal removes.
UPSERT_BOOKING_CONFIG = """
INSERT INTO session_type_booking_configs
    (session_type_id, duration_minutes)
VALUES (
    :session_type_id, :duration_minutes
)
ON CONFLICT (session_type_id) DO UPDATE SET
    duration_minutes = EXCLUDED.duration_minutes
"""

# **The offering is never pinned** (owner, 2026-10-21): it follows the mentor's
# default, which the option above is. **Nor is a pin cleared** (decision 289):
# a pin is the mentor's own choice now, so a re-run leaves it, as it leaves a
# default chosen through `/me/conferencing`. `b2d6f9a1c4e7` already removed the
# pins older loads wrote.

# `SET_PRIMARY_OFFERING` is gone with `primary_session_type_id`. It existed
# because the two tables referenced each other, which forced a three-step write
# order — profile, offering, pointer. With the pointer dropped the cycle is gone
# and the order is just profile, then offering.

# Every enum cast is spelled out: the ETL writes raw SQL, so nothing in Pydantic
# or the ORM sits between a transform bug and the column. The enum is what
# refuses a value the vocabulary does not contain.
UPSERT_SESSION = """
INSERT INTO sessions
    (mentor_id, mentee_id, session_type_id, status, starts_at, duration_minutes,
     topic, booking_message, meeting_provider, meeting_url, external_room_id,
     external_calendar_event_id, created_at, updated_at, legacy_bubble_id)
VALUES
    (:mentor_id, :mentee_id, :session_type_id, :status,
     :starts_at, :duration_minutes, :topic, :booking_message,
     :meeting_provider, :meeting_url, :external_room_id,
     :external_calendar_event_id, COALESCE(:created_at, now()),
     COALESCE(:updated_at, now()), :legacy_bubble_id)
ON CONFLICT (legacy_bubble_id) DO UPDATE SET
    mentor_id                  = EXCLUDED.mentor_id,
    mentee_id                  = EXCLUDED.mentee_id,
    session_type_id            = EXCLUDED.session_type_id,
    status                     = EXCLUDED.status,
    starts_at                  = EXCLUDED.starts_at,
    duration_minutes           = EXCLUDED.duration_minutes,
    topic                      = EXCLUDED.topic,
    booking_message            = EXCLUDED.booking_message,
    meeting_provider           = EXCLUDED.meeting_provider,
    meeting_url                = EXCLUDED.meeting_url,
    external_room_id           = EXCLUDED.external_room_id,
    external_calendar_event_id = EXCLUDED.external_calendar_event_id,
    updated_at                 = EXCLUDED.updated_at
RETURNING id
"""

UPSERT_PARTICIPANT = """
INSERT INTO session_participants
    (session_id, user_id, role, joined_at, attendance_status)
VALUES
    (:session_id, :user_id, :role, :joined_at, :attendance_status)
ON CONFLICT (session_id, user_id) DO UPDATE SET
    role              = EXCLUDED.role,
    joined_at         = EXCLUDED.joined_at,
    attendance_status = EXCLUDED.attendance_status
"""

INSERT_EVENT = """
INSERT INTO session_events
    (session_id, from_status, to_status, actor_id, actor_type, reason_text, reason_code,
     created_at)
VALUES
    (:session_id, :from_status,
     :to_status, :actor_id,
     :actor_type, :reason_text, :reason_code, :created_at)
"""

#: Scoped to the sessions this plan wrote. `expanding=True` is the documented
#: way to bind an `IN` list; an empty plan binds nothing and the statement is
#: skipped rather than sent with an empty list, which PostgreSQL rejects.
DELETE_EVENTS = text("DELETE FROM session_events WHERE session_id IN :session_ids").bindparams(
    bindparam("session_ids", expanding=True)
)


class SessionLoader:
    """All five tables, in dependency order, inside the caller's transaction.

    **Returns nothing.** ``AvailabilityLoader`` returns a count object that
    nothing reads, and repeating that here would add a second unused type. What
    landed is read back from the tables by ``reconcile_sessions``; a count
    handed over by the writer is the writer grading its own homework.
    """

    def __init__(self, connection: AsyncConnection) -> None:
        self._connection = connection

    async def load(self, *, users: dict[str, UUID], plan: SessionPlan) -> None:
        def user_id(bubble_id: str, what: str) -> UUID:
            return known_user(users, bubble_id, what)

        async with timestamps_from_source_across(self._connection, STAMPED_TABLES):
            type_ids = await self._load_session_types(plan, user_id)
            session_ids = await self._load_sessions(plan, type_ids, user_id)
            await self._load_participants(plan, session_ids, user_id)
            await self._load_events(plan, session_ids, users)

    async def _ensure_default_option(self, mentor_user_id: UUID, venue: MeetingProvider) -> None:
        """This mentor's option for ``venue``, created on first sight, and their
        default unless they already have one.

        A migrated mentor has exactly one offering, so on a fresh load this is
        their only option and their default. On a re-run a default already set
        wins, which is how a choice made through ``/me/conferencing`` survives.

        ``venue`` is never ``CUSTOM``: the export carries no URL, and the
        symmetric ``CHECK`` requires one, so the transform maps "External video
        tool" to no venue, like a blank. A mentor with no venue is not called for.
        """
        await self._connection.execute(
            text(UPSERT_CONFERENCING_OPTION),
            {"user_id": mentor_user_id, "provider": venue.value},
        )

    async def _load_session_types(
        self, plan: SessionPlan, user_id: UserResolver
    ) -> dict[str, UUID]:
        type_ids: dict[str, UUID] = {}
        for row in plan.session_types:
            names = {
                "mentor_user_id": user_id(row.mentor_bubble_id, "session type"),
                "name": row.name,
            }
            found = (
                await self._connection.execute(
                    text(FIND_LOADED_TYPE), {**names, "names": [row.name, GENERAL_MENTORSHIP]}
                )
            ).one_or_none()
            if found is None:
                result = await self._connection.execute(text(UPSERT_SESSION_TYPE), names)
                type_id, name = result.scalar_one(), row.name
            else:
                type_id, name = found.id, found.name
            type_ids[row.mentor_bubble_id] = type_id
            # The default form (decision 367), on a type under the current name
            # that never had one: a re-run, or a form the mentor changed, gets
            # nothing. One still under the old name is `adopt_default_form`'s.
            if name == row.name:
                await give_default_form(self._connection, type_id)
            await self._connection.execute(
                text(UPSERT_BOOKING_CONFIG),
                {
                    "session_type_id": type_id,
                    "duration_minutes": row.duration_minutes,
                },
            )
            if row.meeting_venue is not None:
                await self._ensure_default_option(
                    user_id(row.mentor_bubble_id, "session type"), row.meeting_venue
                )
        return type_ids

    async def _load_sessions(
        self,
        plan: SessionPlan,
        type_ids: dict[str, UUID],
        user_id: UserResolver,
    ) -> dict[str, UUID]:
        session_ids: dict[str, UUID] = {}
        for row in plan.sessions:
            result = await self._connection.execute(
                text(UPSERT_SESSION),
                {
                    "mentor_id": user_id(row.mentor_bubble_id, "session mentor"),
                    "mentee_id": user_id(row.mentee_bubble_id, "session mentee"),
                    # Never null: every mentor holding a session gets a type, and
                    # `reconcile_sessions` asserts it — that is the precondition
                    # for making the column NOT NULL in a later revision.
                    "session_type_id": type_ids[row.mentor_bubble_id],
                    "status": row.status.value,
                    "starts_at": row.starts_at,
                    "duration_minutes": row.duration_minutes,
                    "topic": row.topic,
                    "booking_message": row.booking_message,
                    "meeting_provider": (
                        row.meeting_provider.value if row.meeting_provider else None
                    ),
                    "meeting_url": row.meeting_url,
                    "external_room_id": row.external_room_id,
                    "external_calendar_event_id": row.external_calendar_event_id,
                    "created_at": row.created_at,
                    "updated_at": row.updated_at,
                    "legacy_bubble_id": row.legacy_bubble_id,
                },
            )
            session_ids[row.legacy_bubble_id] = result.scalar_one()
        return session_ids

    async def _load_participants(
        self, plan: SessionPlan, session_ids: dict[str, UUID], user_id: UserResolver
    ) -> None:
        for row in plan.participants:
            await self._connection.execute(
                text(UPSERT_PARTICIPANT),
                {
                    "session_id": session_ids[row.session_bubble_id],
                    "user_id": user_id(row.user_bubble_id, "session participant"),
                    "role": row.role.value,
                    "joined_at": row.joined_at,
                    "attendance_status": row.attendance_status.value,
                },
            )

    async def _load_events(
        self, plan: SessionPlan, session_ids: dict[str, UUID], users: dict[str, UUID]
    ) -> None:
        """Delete this plan's events, then write them again.

        The only table here with no key to upsert on. Scoped to the sessions
        this run wrote, so a re-run replaces its own history and touches nobody
        else's — and an empty plan sends no statement at all, because
        PostgreSQL refuses an empty ``IN`` list.
        """
        if not session_ids:
            return
        await self._connection.execute(DELETE_EVENTS, {"session_ids": list(session_ids.values())})
        for row in plan.events:
            await self._connection.execute(
                text(INSERT_EVENT),
                {
                    "session_id": session_ids[row.session_bubble_id],
                    "from_status": row.from_status.value if row.from_status else None,
                    "to_status": row.to_status.value,
                    # Resolved rather than asserted: the transform only writes an
                    # actor it already matched against the user list, so an
                    # unknown one here is a disagreement worth surfacing as None
                    # rather than a crash mid-load.
                    "actor_id": users.get(row.actor_bubble_id or ""),
                    "actor_type": row.actor_type.value,
                    "reason_text": row.reason_text,
                    "reason_code": row.reason_code.value if row.reason_code else None,
                    "created_at": row.created_at,
                },
            )


def session_anchor_map(plan: SessionPlan) -> Sequence[str]:
    """Every session anchor this plan will write, in order.

    Exposed for the script's reporting, so it does not re-derive the list with a
    comprehension of its own — `scripts/` may hold no business rule, and "which
    sessions did this run touch" is one.
    """
    return [row.legacy_bubble_id for row in plan.sessions]
