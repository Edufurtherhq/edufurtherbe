"""Row factories shared by the public-endpoint tests.

**Not a `conftest.py`, deliberately.** It defines no fixtures and no hooks —
only plain helpers — and eighteen test modules import shared helpers by the
bare name `from conftest import ...`, which resolves to whichever `conftest`
reaches `sys.path` first. A nested one shadows `tests/conftest.py` and breaks
every one of them at collection. A module of helpers is a module.

**Here rather than copied into each file.** A public mentor is needed by
several suites, so it lives in one place. The user row itself is
`conftest.add_user`, which every suite now goes through (#454) rather than
writing its own `INSERT INTO users`.

The scope is deliberately narrow: a mentor who may be seen publicly, and one
thing they offer. Availability windows stay with the slots tests, because only
those care.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from uuid import UUID, uuid4

from sqlalchemy import column, text, update
from sqlalchemy import table as sql_table
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from app.domain.enums import ApplicationStage
from app.infra.db.stages import write_session_type_stages
from app.infra.db.triggers import timestamps_from_source
from conftest import PLACEHOLDER, Placeholder, add_user, api_token, grant_admin

LAGOS = "Africa/Lagos"


async def a_person(engine: AsyncEngine, tag: str) -> UUID:
    """An account with nothing on it; ``tag`` only makes a failure readable."""
    async with engine.begin() as conn:
        return await add_user(conn, f"{tag}-{uuid4().hex[:6]}@example.com")


async def set_updated_at(
    conn: AsyncConnection, table: str, row_id: UUID, when: dt.datetime
) -> None:
    """Date a row's last edit, which its trigger would otherwise stamp as now."""
    async with timestamps_from_source(conn, table):
        target = sql_table(table, column("id"), column("updated_at"))
        await conn.execute(update(target).where(target.c.id == row_id).values(updated_at=when))


async def make_public_mentor(
    engine: AsyncEngine,
    tag: str,
    *,
    approved: bool = True,
    listed: bool = True,
    #: Whether the application was submitted: only then may an admin decide it.
    submitted: bool = False,
    timezone: str = LAGOS,
    #: The public profile handle. Every account has one (#684), so the default
    #: is a placeholder, as a first sign-in gives; pass one to address by it.
    slug: str | Placeholder | None = PLACEHOLDER,
    #: Defaults to one built from ``tag``; a demo-domain address makes an
    #: account the analytics leave out.
    email: str | None = None,
) -> UUID:
    """A mentor and their profile, with every reason to be refused as a knob.

    Returns the mentor's user id. No session type — `add_session_type` does
    that, so a test can give one mentor several or none.
    """
    async with engine.begin() as conn:
        mentor = await add_user(
            conn,
            email or f"mentor-{tag}@example.test",
            auth_id=uuid4(),
            first_name="Ada",
            last_name="Lovelace",
            slug=slug,
            primary_role="mentor",
            timezone=timezone,
        )
        await conn.execute(
            text(
                "INSERT INTO mentor_profiles "
                "(user_id, headline, approval_status, listing_status, submitted_at) "
                "VALUES (:u, 'M', :a, :l, CASE WHEN :s THEN now() END)"
            ),
            {
                "u": mentor,
                "s": submitted,
                "a": "approved" if approved else "pending",
                "l": "listed" if listed else "unlisted",
            },
        )
    return mentor


async def add_session_type(
    engine: AsyncEngine,
    mentor: UUID,
    *,
    name: str = "General Mentorship",
    description: str | None = None,
    service_offering: str | None = None,
    application_stage: str | None = None,
    duration: int = 45,
    notice: int | None = 0,
    venue: str | None = None,
    active: bool = True,
    deleted: bool = False,
    config: bool = True,
) -> UUID:
    """One offering for a mentor, with each way of being invisible as a knob."""
    async with engine.begin() as conn:
        session_type = (
            await conn.execute(
                text(
                    "INSERT INTO session_types "
                    "(mentor_user_id, name, description, application_stage, is_active) "
                    "VALUES (:u, :n, :d, :s, :active) RETURNING id"
                ),
                {
                    "u": mentor,
                    "n": name,
                    "d": description,
                    # Dual-written as the app does until the column goes (#215).
                    "s": application_stage,
                    "active": active,
                },
            )
        ).scalar_one()
        if application_stage is not None:
            # The set is where stages are read from (decision 293): written by
            # the app's own writer, on this transaction.
            await write_session_type_stages(
                AsyncSession(bind=conn), session_type, [ApplicationStage(application_stage)]
            )
        if service_offering is not None:
            # The set is where a type's offerings live (#274); the legacy
            # column is no longer read.
            written = await conn.execute(
                text(
                    "INSERT INTO session_type_offerings "
                    "(session_type_id, service_offering_id, position) "
                    "SELECT :t, id, 0 FROM service_offerings WHERE slug = :c"
                ),
                {"t": session_type, "c": service_offering},
            )
            # Loud on a typo: an unknown slug would otherwise insert nothing and
            # leave the type silently unclassified.
            assert written.rowcount == 1, f"no service offering {service_offering!r}"
        if venue is not None:
            # **Venue is a reference now, not a column on the config.** The
            # offering points at one of the mentor's conferencing options, and
            # `UNIQUE (user_id, provider)` means two offerings on the same venue
            # share one row — hence the upsert rather than a plain insert.
            #
            # `custom` gets a URL because the `CHECK` is symmetric and refuses
            # the provider without one. A caller asking for `custom` is asking
            # for a reachable custom venue; supplying the URL here is what makes
            # the factory able to build the state at all.
            option = (
                await conn.execute(
                    text(
                        "INSERT INTO mentor_conferencing_options "
                        "(user_id, provider, custom_url) VALUES (:u, :p, :url) "
                        "ON CONFLICT (user_id, provider) "
                        "DO UPDATE SET provider = EXCLUDED.provider RETURNING id"
                    ),
                    {
                        "u": mentor,
                        "p": venue,
                        "url": f"https://example.test/{mentor}" if venue == "custom" else None,
                    },
                )
            ).scalar_one()
            await conn.execute(
                text("UPDATE session_types SET conferencing_option_id = :o WHERE id = :t"),
                {"o": option, "t": session_type},
            )
        if config:
            #: `min_notice_minutes` is omitted when the caller passes `None`, and
            #: that is the *only* path that can exercise its server default. Both
            #: this factory and the slot suite's own fixture named the column
            #: unconditionally, so no test could construct an offering that takes
            #: the platform floor — which is precisely what the notice PR
            #: changes. Defaulting to `0` rather than `None` is deliberate: most
            #: tests want no notice window in the way of the slot maths.
            columns = "(session_type_id, duration_minutes"
            values = "(:t, :d"
            params: dict[str, object] = {"t": session_type, "d": duration}
            if notice is not None:
                columns += ", min_notice_minutes"
                values += ", :n"
                params["n"] = notice
            await conn.execute(
                text(f"INSERT INTO session_type_booking_configs {columns}) VALUES {values})"),  # noqa: S608
                params,
            )
        if deleted:
            # After the config exists, which is the order a real deletion takes:
            # the config row stays and the join still finds it, so only the
            # predicate keeps this offering out.
            await conn.execute(
                text("UPDATE session_types SET deleted_at = now() WHERE id = :t"),
                {"t": session_type},
            )
    return session_type


async def add_availability(
    engine: AsyncEngine,
    mentor: UUID,
    *,
    day_of_week: int = 1,
    start: str = "09:00",
    end: str = "12:00",
    timezone: str = LAGOS,
    active: bool = True,
    deleted: bool = False,
) -> None:
    """One weekly window, with each way of not counting as a knob.

    Shared because discovery made this the fourth place the same insert was
    written. The other three are inline in the slots and session-type suites and
    predate this file; they are candidates for the same treatment whenever
    somebody is in there anyway.
    """
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO availability_rules "
                "(mentor_user_id, day_of_week, start_time, end_time, timezone, "
                " is_active, deleted_at) "
                "VALUES (:u, :d, :s, :e, :z, :a, CASE WHEN :x THEN now() END)"
            ),
            {
                "u": mentor,
                "d": day_of_week,
                # asyncpg binds a `time` column from a `time` object, not a
                # string — the other suites inline the literal in SQL and so
                # never meet this.
                "s": dt.time.fromisoformat(start),
                "e": dt.time.fromisoformat(end),
                "z": timezone,
                "a": active,
                "x": deleted,
            },
        )


async def make_bookable_mentor(engine: AsyncEngine, tag: str, **knobs: object) -> UUID:
    """A mentor who actually appears in discovery: public, offering, and free hours.

    Three things have to be true at once, and each is a separate reason to be
    missing — so the refusal tests build this and remove exactly one.
    """
    mentor = await make_public_mentor(engine, tag, **knobs)  # type: ignore[arg-type]
    await add_session_type(engine, mentor)
    await add_availability(engine, mentor)
    return mentor


async def make_institution(engine: AsyncEngine, name: str, *, status: str = "approved") -> UUID:
    """A catalogue school from the registry; `pending_review` is the state of a
    school a user typed that nobody has curated."""
    async with engine.begin() as conn:
        return (
            await conn.execute(
                text(
                    "INSERT INTO institutions (name, domain, source, status) "
                    "VALUES (:n, :d, 'hipolabs', :s) RETURNING id"
                ),
                {"n": name, "d": f"{uuid4().hex[:8]}.example", "s": status},
            )
        ).scalar_one()


async def add_education(
    engine: AsyncEngine,
    user: UUID,
    *,
    #: `None` leaves `degree_level_id` null, which the column permits and the
    #: API write path allows — a user may record a school without saying what
    #: level it was.
    level: str | None = "doctorate",
    #: What the card shows and what a mentee thinks of as the subject.
    course: str | None = "Mathematics",
    #: A *different* column holding degree names — `BSc (Bachelor of Science)`.
    #: Both are searchable and only `course` is displayed; naming them apart
    #: here is the point, because one helper that wrote whichever of the two
    #: its author had in mind is how they were confused in the first place.
    program: str | None = None,
    school: str = "Washington University",
    abbreviation: str | None = None,
    institution: bool = True,
    #: An existing catalogue row to link, so several entries share one school.
    institution_id: UUID | None = None,
    date_end: str = "2026-01-01",
    deleted: bool = False,
) -> UUID:
    """One education entry, with every axis the card reads as a knob.

    `institution=False` leaves `institution_id` null so the card must fall back
    to `school_name_raw` — the pair ADR 0008 point 5 exists for, where an
    unmatched school still displays what the user typed.
    """
    if institution and institution_id is None:
        institution_id = await make_institution(engine, school)
    async with engine.begin() as conn:
        return (
            await conn.execute(
                text(
                    "INSERT INTO education_entries "
                    "(user_id, school_name_raw, institution_id, degree_level_id, "
                    " degree_abbreviation, study_course, study_program, date_end, deleted_at) "
                    "SELECT :u, :raw, :inst, "
                    "       (SELECT id FROM degree_levels WHERE slug = :level), "
                    "       :abbrev, :course, :program, :ends, "
                    "       CASE WHEN :deleted THEN now() END RETURNING id"
                ),
                {
                    "u": user,
                    "raw": school,
                    "inst": institution_id,
                    "abbrev": abbreviation,
                    "course": course,
                    "program": program,
                    "ends": dt.date.fromisoformat(date_end),
                    "level": level,
                    "deleted": deleted,
                },
            )
        ).scalar_one()


async def mark_open(engine: AsyncEngine, mentor: UUID) -> None:
    """Give the mentor a fresh next free time, so their state reads `open` when
    they are taking bookings (`none` when they are not: the time is gated)."""
    at = (dt.datetime.now(dt.UTC) + dt.timedelta(days=3)).replace(microsecond=0)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO mentor_next_availability "
                "(mentor_user_id, next_available_at, bookable_until, computed_at) "
                "VALUES (:u, :at, :until, now())"
            ),
            {"u": mentor, "at": at, "until": at - dt.timedelta(hours=1)},
        )
        await conn.execute(
            text("DELETE FROM mentor_availability_changes WHERE mentor_user_id = :u"),
            {"u": mentor},
        )


async def add_completed_sessions(
    engine: AsyncEngine, mentor: UUID, count: int, *, status: str = "completed"
) -> None:
    """Sessions in a terminal state, spaced so the overlap constraint stays happy.

    `sessions_no_mentor_double_booking` only covers live statuses, so completed
    rows could overlap — they are spaced anyway, because a fixture that relies on
    a constraint not applying breaks the day the constraint widens.
    """
    async with engine.begin() as conn:
        mentee = await add_user(
            conn,
            f"mentee-{uuid4()}@example.test",
            first_name="Mentee",
            primary_role="mentee",
            timezone="Africa/Lagos",
        )
        session_type = (
            await conn.execute(
                text("SELECT id FROM session_types WHERE mentor_user_id = :m LIMIT 1"),
                {"m": mentor},
            )
        ).scalar_one_or_none()
        for index in range(count):
            await conn.execute(
                text(
                    "INSERT INTO sessions "
                    "(mentor_id, mentee_id, session_type_id, starts_at, duration_minutes, status) "
                    "VALUES (:m, :e, :t, :starts, 45, "
                    "        :status)"
                ),
                {
                    "m": mentor,
                    "e": mentee,
                    "t": session_type,
                    "starts": dt.datetime.now(dt.UTC) - dt.timedelta(days=index + 1),
                    "status": status,
                },
            )


async def add_scheduling_window(
    engine: AsyncEngine,
    session_type: UUID,
    *,
    day_of_week: int = 1,
    start: str = "17:00",
    end: str = "20:00",
    timezone: str = LAGOS,
    active: bool = True,
) -> None:
    """One weekly window on a single offering, which **replaces** the mentor's
    general availability for that offering rather than intersecting it."""
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO session_type_scheduling_windows "
                "(session_type_id, day_of_week, start_time, end_time, timezone, is_active) "
                "VALUES (:t, :d, :s, :e, :z, :a)"
            ),
            {
                "t": session_type,
                "d": day_of_week,
                "s": dt.time.fromisoformat(start),
                "e": dt.time.fromisoformat(end),
                "z": timezone,
                "a": active,
            },
        )


async def add_block(engine: AsyncEngine, mentor: UUID, day: object) -> None:
    """A whole-day block, in the mentor's zone. Exceptions subtract from windows
    and from general availability alike."""
    import datetime as _dt

    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO availability_exceptions "
                "(mentor_user_id, type, date_range, timezone) "
                "VALUES (:u, 'block', daterange(:d, :e), :z)"
            ),
            {"u": mentor, "d": day, "e": day + _dt.timedelta(days=1), "z": LAGOS},
        )


async def until_blocked(engine: AsyncEngine, racer: asyncio.Task[object] | None = None) -> None:
    """Wait for a second writer to actually be waiting on a lock.

    **Rather than sleeping for a plausible interval**, which would make this
    test pass or fail on how busy the machine is. Polling an observable state
    is what makes the interleaving deterministic; a fixed wait would leave the
    second writer still doing its pre-check on a slow run, where it would see
    the committed row and be refused by the *check* instead of the constraint —
    the test would go green for the wrong reason, which is worse than flaking.

    Given `racer`, the task expected to block, one that ends instead stops the
    wait at once, and its own exception is what the test reports.

    Extracted here when reviews needed the same interleaving. It was private to
    the booking test until a second caller existed, which is the shape
    non-negotiable #8 asks for rather than a copy.
    """
    # Up to about half a minute: a slow machine is not a missing lock.
    for _ in range(3000):
        await asyncio.sleep(0.01)
        async with engine.connect() as conn:
            waiting = (
                await conn.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE datname = current_database() AND wait_event_type = 'Lock'"
                    )
                )
            ).scalar_one()
        if waiting:
            return
        if racer is not None and racer.done():
            await racer
            break
    raise AssertionError("the second writer never blocked, so nothing raced")


async def add_session(
    engine: AsyncEngine,
    mentor: UUID,
    *,
    status: str = "completed",
    minutes: int = 45,
    mentee: UUID | None = None,
    attendance: str | None = "attended",
    days_ago: int = 1,
    participant: bool = True,
    #: The mentee's own attendance row. Real sessions have two participants,
    #: and a fixture with only the mentor's cannot tell a query scoped to the
    #: mentor from one that reads whichever row it finds first.
    mentee_attendance: str | None = None,
    #: An exact start, overriding `days_ago`, for a test about a boundary.
    starts_at: dt.datetime | None = None,
) -> UUID:
    """One session, with every axis a stat reads as a knob.

    `participant=False` leaves the mentor with no `session_participants` row —
    the state of two of the 105 dev bookings, which have no tracker and so carry
    no attendance fact at all.
    """
    async with engine.begin() as conn:
        if mentee is None:
            mentee = await add_user(
                conn,
                f"mentee-{uuid4()}@example.test",
                first_name="Mentee",
                primary_role="mentee",
                timezone="UTC",
            )
        session_type = (
            await conn.execute(
                text("SELECT id FROM session_types WHERE mentor_user_id = :m LIMIT 1"),
                {"m": mentor},
            )
        ).scalar_one_or_none()
        session_id = (
            await conn.execute(
                text(
                    "INSERT INTO sessions "
                    "(mentor_id, mentee_id, session_type_id, starts_at, duration_minutes, status) "
                    "VALUES (:m, :e, :t, :s, :d, :st) RETURNING id"
                ),
                {
                    "m": mentor,
                    "e": mentee,
                    "t": session_type,
                    "s": starts_at or dt.datetime.now(dt.UTC) - dt.timedelta(days=days_ago),
                    "d": minutes,
                    "st": status,
                },
            )
        ).scalar_one()
        if participant:
            await conn.execute(
                text(
                    "INSERT INTO session_participants "
                    "(session_id, user_id, role, attendance_status) "
                    "VALUES (:s, :u, 'mentor', :a)"
                ),
                {"s": session_id, "u": mentor, "a": attendance},
            )
        if mentee_attendance is not None:
            await conn.execute(
                text(
                    "INSERT INTO session_participants "
                    "(session_id, user_id, role, attendance_status) "
                    "VALUES (:s, :u, 'mentee', :a)"
                ),
                {"s": session_id, "u": mentee, "a": mentee_attendance},
            )
        return session_id


async def token_for(engine: AsyncEngine, user: UUID, *, auth_id: UUID | None = None) -> str:
    """A bearer token authenticating as the existing ``user``.

    `users.auth_id` is what `get_current_user` matches the token's subject
    against. `make_public_mentor` generates one and does not hand it back, and
    `add_user` leaves it null — the state every migrated user starts in and one
    no token can match. So this writes a known value rather than reading either
    back, and one helper covers both (#448).

    Pass ``auth_id`` when the caller keeps the identity to mint more tokens
    with `api_token`. Each call replaces the user's identity, so a token from
    an earlier call for the same user stops matching.
    """
    auth_id = uuid4() if auth_id is None else auth_id
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE users SET auth_id = :a WHERE id = :u"), {"a": auth_id, "u": user}
        )
    return api_token(auth_id)


async def mentee_of(engine: AsyncEngine, session_id: UUID) -> UUID:
    """Who a session made by `add_session` is with."""
    async with engine.begin() as conn:
        mentee = await conn.execute(
            text("SELECT mentee_id FROM sessions WHERE id = :s"), {"s": session_id}
        )
        return UUID(str(mentee.scalar_one()))


async def ended_by(
    engine: AsyncEngine,
    session_id: UUID,
    actor: UUID | None,
    to: str,
    *,
    at: dt.datetime | None = None,
    kind: str | None = None,
) -> None:
    """The event a transition writes: who moved the session to ``to``, and when
    (now unless ``at`` says otherwise). ``kind`` is the `actor_type`, `user`
    for a named actor and `system` for none unless given."""
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO session_events (session_id, from_status, to_status, actor_id, "
                "actor_type, created_at) "
                "VALUES (:s, 'confirmed', :to, :a, :t, COALESCE(CAST(:at AS timestamptz), now()))"
            ),
            {
                "s": session_id,
                "to": to,
                "a": actor,
                "t": kind or ("user" if actor else "system"),
                "at": at,
            },
        )


async def cancelled(
    engine: AsyncEngine,
    mentor: UUID,
    by: str,
    *,
    days_ago: int = 3,
    cancelled_days_ago: int | None = None,
    starts_at: dt.datetime | None = None,
    at: dt.datetime | None = None,
) -> UUID:
    """A session starting ``days_ago`` (negative is ahead) or at ``starts_at``,
    cancelled ``cancelled_days_ago`` (default: the same day it was for) or at
    ``at``, by `mentor`, `mentee`, nobody named (`system`), or the mentor's own
    id acting as an admin (`admin`)."""
    session_id = await add_session(
        engine,
        mentor,
        status="cancelled",
        attendance="pending",
        days_ago=days_ago,
        starts_at=starts_at,
    )
    actor = {
        "mentor": mentor,
        "mentee": await mentee_of(engine, session_id),
        "system": None,
        "admin": mentor,
    }[by]
    if at is None:
        ago = days_ago if cancelled_days_ago is None else cancelled_days_ago
        at = dt.datetime.now(dt.UTC) - dt.timedelta(days=ago)
    kind = "admin" if by == "admin" else None
    await ended_by(engine, session_id, actor, "cancelled", at=at, kind=kind)
    return session_id


# The admin Mentors page (decision 297): a status transition, an applicant, an
# approved mentor, and an admin token.


async def admin_token(engine: AsyncEngine, role: str = "limited_access") -> str:
    """A token for a fresh user holding a live ``role`` grant."""
    auth_id = uuid4()
    async with engine.begin() as conn:
        user = await add_user(
            conn, f"admin-{auth_id}@example.test", auth_id=auth_id, timezone="UTC"
        )
        await grant_admin(conn, user, role)
    return api_token(auth_id)


async def status_event(
    engine: AsyncEngine,
    mentor: UUID,
    status_type: str,
    *,
    by: UUID | None,
    reason: str | None = None,
    days_ago: float = 0,
    #: An exact instant instead of ``days_ago``, for a test that measures
    #: between two rows written in different transactions.
    at: dt.datetime | None = None,
) -> None:
    """One status transition; the trigger projects it onto the profile."""
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO mentor_status_events "
                "(mentor_user_id, status_type, reason, created_by, created_at) "
                "VALUES (:m, :t, :r, :b, "
                "COALESCE(:at, now() - make_interval(secs => :s)))"
            ),
            {
                "m": mentor,
                "t": status_type,
                "r": reason,
                "b": by,
                "s": days_ago * 86400,
                "at": at,
            },
        )


async def applicant(engine: AsyncEngine, tag: str, *, days_waiting: float = 2) -> UUID:
    mentor = await make_public_mentor(engine, tag, approved=False, listed=False)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE mentor_profiles SET submitted_at = now() - make_interval(secs => :s) "
                "WHERE user_id = :m"
            ),
            {"m": mentor, "s": days_waiting * 86400},
        )
    return mentor


async def approved(engine: AsyncEngine, tag: str) -> UUID:
    mentor = await make_public_mentor(engine, tag, approved=False, listed=False)
    await status_event(engine, mentor, "approved", by=None, days_ago=10)
    await status_event(engine, mentor, "listed", by=None, days_ago=10)
    return mentor


async def add_question(
    engine: AsyncEngine,
    session_type: UUID,
    question_text: str = "What do you want to cover?",
    *,
    question_type: str = "free_text",
    required: bool = False,
    order: int = 0,
    allows_multiple: bool = False,
    options: tuple[str, ...] = (),
    deleted: bool = False,
) -> tuple[UUID, list[UUID]]:
    """A question on ``session_type``, and its options' ids in order. The one
    copy: the intake, booking and drawer tests all write questions with it."""
    async with engine.begin() as conn:
        question = (
            await conn.execute(
                text(
                    "INSERT INTO session_type_questions (session_type_id, question_text, "
                    " question_type, is_required, display_order, allows_multiple, deleted_at) "
                    "VALUES (:t, :q, :k, :r, :o, :m, CASE WHEN :d THEN now() END) RETURNING id"
                ),
                {
                    "t": session_type,
                    "q": question_text,
                    "k": question_type,
                    "r": required,
                    "o": order,
                    "m": allows_multiple,
                    "d": deleted,
                },
            )
        ).scalar_one()
        option_ids = []
        for position, option_text in enumerate(options):
            option_ids.append(
                (
                    await conn.execute(
                        text(
                            "INSERT INTO session_type_question_options "
                            "(question_id, option_text, sort_order) VALUES (:q, :t, :p) "
                            "RETURNING id"
                        ),
                        {"q": question, "t": option_text, "p": position},
                    )
                ).scalar_one()
            )
    return question, option_ids


async def a_review(
    engine: AsyncEngine, *, about: UUID, by: UUID, value: int = 5, words: str = "Fine."
) -> UUID:
    """A published review of a mentor; ``value`` is its headline rating."""
    async with engine.begin() as conn:
        written = await conn.execute(
            text(
                "INSERT INTO reviews (reviewed_by, reviewed_for, communication_rating, "
                "knowledge_rating, practicality_rating, support_rating, valuable_rating, "
                "nps_recommend_score, public_review) "
                "VALUES (:by, :about, 3, 3, 3, 3, :value, 9, :words) RETURNING id"
            ),
            {"by": by, "about": about, "value": value, "words": words},
        )
        return UUID(str(written.scalar_one()))


async def set_origin(engine: AsyncEngine, user: UUID, code: str) -> None:
    """Where ``user`` is from, on a profile made here if they have none."""
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO user_profiles (user_id, origin_country_id) "
                "VALUES (:u, (SELECT id FROM countries WHERE code = :c)) "
                "ON CONFLICT (user_id) DO UPDATE SET origin_country_id = EXCLUDED.origin_country_id"
            ),
            {"u": user, "c": code},
        )


async def a_named_person(
    engine: AsyncEngine,
    email: str,
    *,
    first: str | None = "Amara",
    last: str | None = "Okafor",
    role: str = "mentee",
    deleted: bool = False,
) -> UUID:
    """A plain account, by the names a screen shows."""
    async with engine.begin() as conn:
        return await add_user(
            conn,
            email.lower(),
            first_name=first,
            last_name=last,
            primary_role=role,
            timezone="UTC",
            deleted_at=dt.datetime(2026, 1, 1, tzinfo=dt.UTC) if deleted else None,
        )


async def a_reviewed_session(
    engine: AsyncEngine, review: UUID, *, mentor: UUID, mentee: UUID
) -> UUID:
    """Attach a completed session to a review, as a written one has."""
    session_id = await add_session(engine, mentor, mentee=mentee, participant=False)
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE reviews SET session_id = :s WHERE id = :r"), {"s": session_id, "r": review}
        )
    return UUID(str(session_id))
