"""Platform infrastructure: tables that serve every feature and belong to none.

Two tables now, and the module exists rather than the rows joining
``sessions.py`` because the subject is different (#33). ``idempotency_keys``
does not describe a booking; it describes *a request that must not happen
twice*, and the next two tables the canonical package puts beside it —
``outbox_events`` and ``feature_flags`` — are the same kind of thing.
``outbox_events`` has since arrived, which is the argument holding: it carries
notifications today and the package designed it for analytics dispatch, and
neither is a session.

Named for `08_features_platform.sql`, which is where the package puts all three.
"""

import datetime
import uuid

from sqlalchemy import (
    TIMESTAMP,
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import BYTEA, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.enums import LinkVia, NotificationPreferenceType, ShareMethod
from app.domain.link_tracking import DAY_KEY_BYTES, MAX_REFERRER_HOST, VISITOR_KEY_BYTES
from app.infra.db.base import Base, TimestampMixin
from app.infra.db.types import check_is_known, str_enum

#: How long a stored answer stays replayable, as SQL.
#:
#: **Written the way PostgreSQL renders it rather than the way a human would**
#: — ``'24:00:00'::interval``, not ``interval '24 hours'``. The two are the same
#: value and the database normalises to the first, and
#: ``test_every_declared_server_default_matches_the_database`` compares the
#: declared text against the stored one. That guard exists because
#: ``alembic check`` does not diff server defaults at all, so a model drifting
#: from its column is otherwise silent until somebody autogenerates from it.
#:
#: Named once and imported by the reclaim path in ``infra/db/idempotency.py``,
#: which sets ``expires_at`` explicitly: two windows that disagree would be a
#: defect nobody could see, because the row would simply live for whichever
#: wrote last.
TTL_SQL = "'24:00:00'::interval"


class IdempotencyKey(TimestampMixin, Base):
    """One client-supplied key, the request it stood for, and the answer given.

    **A flaky connection retrying a booking must not create two sessions.** The
    client sends ``Idempotency-Key``; the first request stores its response here
    and every replay is served from it. See ADR 0024.

    **Surrogate ``id``, where the package makes ``key`` the primary key.** ADR
    0015 admits no exception and non-negotiable #10 prescribes the resolution —
    the invariant the natural key carried is re-declared as ``UNIQUE`` below.

    **That unique is ``(user_id, key)``, not ``(key)``, and this is a second and
    separate divergence from the package.** It follows from the lookup being
    scoped to the caller, which it must be: a key row holds a stored *response
    body*, so an unscoped read would serve one user another user's booking. Once
    the read is scoped, a global unique key space is a defect rather than a
    stricter rule — user B sending a key user A already holds finds nothing on
    the scoped select and then collides on the insert, which is a failure with
    no correct answer to give. Scoping per caller is also what Stripe does, and
    the reason is the same.

    ``NULLS NOT DISTINCT`` because ``user_id`` is nullable — the package leaves
    room for an idempotent endpoint that takes no token, and under the default
    ``NULLS DISTINCT`` two anonymous requests sharing a key would both be
    inserted, which is the one case the table exists to prevent.

    **``expires_at`` is enforced by the queries, not by a job.** A row past it is
    invisible to the lookup and is *reclaimed in place* by the next reservation
    for the same key, so correctness never depends on a sweep. A sweep does run,
    for retention (#353): ``response_body`` holds the mentee's own words, so the
    daily ``sweep-intake-files`` job deletes rows an hour past ``expires_at``
    (``idempotency.sweep_expired_keys``).
    """

    __tablename__ = "idempotency_keys"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("uuid_generate_v7()")
    )

    key: Mapped[str] = mapped_column(Text, nullable=False)
    #: Nullable, per the package. Every writer today is authenticated, so this
    #: is null on no row that exists — but making it `NOT NULL` would be a
    #: divergence bought with nothing, and `NULLS NOT DISTINCT` already makes
    #: the anonymous case behave.
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE")
    )

    #: `"POST /api/v1/sessions"`. Informational: the fingerprint below already
    #: covers the endpoint, so a key reused across two endpoints is caught as a
    #: mismatch rather than by comparing this column. It is kept because a
    #: replay served from the wrong endpoint is the failure this table would be
    #: blamed for, and a human reading the row needs to see which one it was.
    endpoint: Mapped[str] = mapped_column(Text, nullable=False)
    #: A hash of the request, not the request. Booking bodies are small, but a
    #: stored body is a second copy of user input with its own retention
    #: question, and the only thing this column is ever asked is *is it the
    #: same*.
    request_hash: Mapped[str] = mapped_column(Text, nullable=False)

    #: Null until the work finishes. The pair `(response_body, completed_at)` is
    #: what separates a reservation from an answer: a row with `locked_at` and
    #: no `completed_at` is a request in flight, and a replay of it is refused
    #: rather than answered with a null body.
    response_body: Mapped[dict[str, object] | None] = mapped_column(JSONB)
    status_code: Mapped[int | None] = mapped_column()

    locked_at: Mapped[datetime.datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    completed_at: Mapped[datetime.datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    expires_at: Mapped[datetime.datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=text(f"now() + {TTL_SQL}"),
    )

    __table_args__ = (
        # The invariant `key text PRIMARY KEY` carried in the package, scoped to
        # the caller for the reason in the class docstring. `postgresql_nulls_not_
        # distinct` is PostgreSQL 15+; this project is on 17.
        Index(
            "uq_idempotency_keys_user_key",
            "user_id",
            "key",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
        # The retention job's read, and nothing else uses it. Kept from the
        # package: a table nothing sweeps grows without bound, and the job that
        # sweeps it needs this to not scan.
        Index("ix_idempotency_keys_expires_at", "expires_at"),
    )


class OutboxEvent(TimestampMixin, Base):
    """Something that happened, and somebody who is owed a message about it.

    **Written in the same transaction as the fact it describes.** That is the
    whole reason the table exists: a session and the intent to tell somebody
    about it commit together or neither does, so there is no window where a
    booking exists and nobody will ever hear, and none where somebody hears
    about a booking that rolled back.

    **The package designed this for analytics dispatch and it fits unchanged.**
    ``destination`` answers *where does this go*; a channel is the same
    question, so notifications write ``'email'`` and analytics events write
    ``'analytics'`` (PRD 30) into the same table without either knowing about
    the other.

    **One divergence from the canonical DDL**: ``destination`` has no default,
    where the package's is ``'posthog'`` (dropped by ``e2a9c4f7b153``). A row
    that named no destination was swept as a message; every writer names one.

    **No foreign key on ``entity_id``**, and the package has none either. The
    column points at whichever table ``entity_type`` names, so a key could only
    reference one of them — and an outbox that cannot describe a second entity
    type is an outbox for one feature.
    """

    __tablename__ = "outbox_events"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("uuid_generate_v7()")
    )

    #: The `Notification` member, as text. Not a `CHECK`ed vocabulary: this
    #: column also carries analytics event names the product has not written
    #: yet, and constraining it to today's notifications would make the
    #: package's own use of the table illegal.
    event_type: Mapped[str] = mapped_column(Text, nullable=False)

    entity_type: Mapped[str] = mapped_column(Text, nullable=False)
    entity_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)

    #: The recipient's id and the template's variables. **An id rather than an
    #: address**, so the drain resolves it at send time and somebody who changes
    #: their email between the enqueue and the send is written to at the new
    #: one.
    payload: Mapped[dict[str, object]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'")
    )

    #: A `Channel` value. Each drain selects its own, never "not push".
    destination: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'pending'"))

    #: Incremented on every attempt whatever the outcome, which is what makes
    #: the retry bound a bound rather than a suggestion.
    attempts: Mapped[int] = mapped_column(nullable=False, server_default=text("0"))
    sent_at: Mapped[datetime.datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    error_detail: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'sent', 'failed', 'skipped')",
            name="status_is_known",
        ),
        # **Partial on pending**, where the package's index is not. The drain
        # asks for exactly this and nothing else reads the table by date, and
        # this table keeps every row it has ever written — so a full index would
        # be almost entirely rows the query discards.
        Index(
            "ix_outbox_events_pending",
            "created_at",
            postgresql_where=text("status = 'pending'"),
        ),
        # **At most one reminder per session per kind per recipient, whatever
        # QStash does.**
        # A retried callback would otherwise queue an identical second email;
        # nothing else in this table stops it, because two rows differing only
        # by id are exactly what it is normally for. ADR 0015 prescribes this
        # shape — a natural key re-declared as `UNIQUE` — so the index is the
        # sanctioned form rather than a workaround.
        #
        # Partial on the reminder shape, so it constrains nothing else: every
        # other message writes no `kind` and is skipped entirely.
        Index(
            "uq_outbox_events_reminder",
            "entity_id",
            "event_type",
            text("(payload ->> 'kind')"),
            # **The recipient, and it was missing until a reminder went to two
            # people.** The outbox writes one row per person so a send failing
            # for one is retried for that one; without this the second row
            # conflicts with the first and is dropped in silence — one party
            # reminded, the other not, nothing saying so.
            text("(payload ->> 'recipient_id')"),
            # And the channel: a reminder's push row agrees with its email row
            # on everything above (decision 312).
            "destination",
            unique=True,
            postgresql_where=text("payload ? 'kind'"),
        ),
        # The tag drain's "is there a later row for this contact and tag?"
        # (`outbox._superseded`), over the tag rows only (d3f8a6c2e517).
        Index(
            "ix_outbox_events_tag_contact",
            text("(payload ->> 'recipient_id')"),
            text("(payload ->> 'tag')"),
            "created_at",
            postgresql_where=text("destination = 'emailit_tag'"),
        ),
    )


class FeatureInterest(TimestampMixin, Base):
    """Somebody asking to be told when a feature ships (#365).

    **Belongs here rather than beside any feature**, which is the request: the
    row says *this person is waiting for this thing*, and the thing is named by
    an open slug that may belong to any part of the product. A table scoped to
    integrations, or to payments, would have left Explore's cut button still
    cut.

    **No status column.** A row exists or it does not, and `notified_at` says
    whether the send has happened — the three states a status would enumerate
    are already readable from two facts, and the third (*withdrawn*) is the
    absence of the row, because `DELETE` is what withdrawing is.
    """

    __tablename__ = "feature_interest"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("uuid_generate_v7()")
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )

    #: An open slug, shape-checked and nothing more. `domain/interest.py` holds
    #: the pattern and the `CHECK` below is its second copy, pinned by a test.
    feature: Mapped[str] = mapped_column(Text, nullable=False)

    #: Null until somebody has been told. **Here so the send cannot tell one
    #: person twice** — the send itself does not exist yet, and building the
    #: column with the table costs nothing while retro-fitting it onto rows
    #: that have already been notified is guesswork.
    #:
    #: **A send reads recipients through `interest_store.waiting_for` only**,
    #: which drops soft-deleted accounts (#374). The foreign key cascades a
    #: *hard* delete, but a `users.deleted_at` leaves every row here intact —
    #: somebody registers today and closes their account next month, which no
    #: scoping on the write can prevent. So a row existing is not a claim that
    #: its account can still be contacted.
    notified_at: Mapped[datetime.datetime | None] = mapped_column(TIMESTAMP(timezone=True))

    __table_args__ = (
        # **What makes a second press free.** The writer is an
        # `ON CONFLICT DO NOTHING` against this, so pressing twice is pressing
        # once with no header and no read-then-write race. It serves the
        # caller's own list too, `user_id` being leading.
        Index("uq_feature_interest_user_feature", "user_id", "feature", unique=True),
        # The send's read: who is still waiting for one feature. Partial,
        # because a notified row is never selected again.
        Index(
            "ix_feature_interest_unnotified",
            "feature",
            postgresql_where=text("notified_at IS NULL"),
        ),
        # **The bare suffix, not the full name.** `NAMING_CONVENTION["ck"]` is
        # `ck_%(table_name)s_%(constraint_name)s`, so passing the already-prefixed
        # name rendered `ck_feature_interest_ck_feature_interest_feature_is_a_slug`
        # — a model disagreeing with the database about what the constraint is
        # called, which only bites later, when a migration drops or renames it by
        # the model's name and targets something that does not exist.
        CheckConstraint(
            "feature ~ '^[a-z][a-z0-9_]{1,39}$'",
            name="feature_is_a_slug",
        ),
    )


class NotificationChannelPreference(TimestampMixin, Base):
    """Which channels one person wants one kind of email on (Messages PRD,
    decision 303), in the package's shape (`07_communications.sql`).

    **A missing row is the default**, so only somebody who flipped a switch has
    one. The package's composite key is `UNIQUE (user_id, notification_type)`
    with the generated `id` (ADR 0015). Only `email` is read today, for the
    unread message emails; the other channels keep the package's defaults so a
    later switch is a write, not a migration. Cascades with the person: a
    preference is meaningless without them.
    """

    __tablename__ = "notification_channel_preferences"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("uuid_generate_v7()")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    notification_type: Mapped[NotificationPreferenceType] = mapped_column(
        str_enum(NotificationPreferenceType), nullable=False
    )
    in_app: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    email: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    push: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    whatsapp: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))

    __table_args__ = (
        UniqueConstraint(
            "user_id", "notification_type", name="uq_notification_channel_preferences_user_type"
        ),
        CheckConstraint(
            check_is_known("notification_type", NotificationPreferenceType),
            name="notification_type_is_known",
        ),
    )


class UserActivityDay(Base):
    """One day a person used the platform signed in (decision 342): the
    weekly and monthly active users the admin Overview counts. Insert only.

    ``day`` is the UTC date of the request. ``UNIQUE (user_id, day)`` keeps one
    row a day, so recording is ``ON CONFLICT DO NOTHING``; ``(day, user_id)``
    serves counting a range of days. Goes with the person: cascades on delete,
    and the account purge deletes it (``account_purge._OWN_ROWS``).
    """

    __tablename__ = "user_activity_days"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("uuid_generate_v7()")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    day: Mapped[datetime.date] = mapped_column(Date, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )

    __table_args__ = (
        UniqueConstraint("user_id", "day", name="uq_user_activity_days_user_day"),
        Index("ix_user_activity_days_day_user_id", "day", "user_id"),
    )


class MentorProfileVisit(Base):
    """One visitor's first look at a mentor's public profile on one UTC day
    (decision 346). Insert only; our own record of profile visits from launch.

    ``visitor_key`` is a keyed hash of who was looking, never who they are: the
    signed-in user, or a guest's address and browser, and the mentor, hashed
    under the day's random key (``domain.link_tracking.visitor_key``,
    ``VisitorDayKey``), which is deleted after its day. ``UNIQUE
    (mentor_user_id, day, visitor_key)`` makes a repeat on the same day a no-op,
    so recording is ``ON CONFLICT DO NOTHING`` and a race cannot count twice.
    ``via`` and ``referrer_host`` are the first visit's. Goes with the mentor.
    """

    __tablename__ = "mentor_profile_visits"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("uuid_generate_v7()")
    )
    mentor_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    day: Mapped[datetime.date] = mapped_column(Date, nullable=False)
    visitor_key: Mapped[bytes] = mapped_column(BYTEA, nullable=False)
    signed_in: Mapped[bool] = mapped_column(Boolean, nullable=False)
    via: Mapped[LinkVia | None] = mapped_column(str_enum(LinkVia))
    referrer_host: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime.datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )

    __table_args__ = (
        UniqueConstraint(
            "mentor_user_id", "day", "visitor_key", name="uq_mentor_profile_visits_visitor_day"
        ),
        CheckConstraint(
            f"octet_length(visitor_key) = {VISITOR_KEY_BYTES}", name="visitor_key_is_a_digest"
        ),
        CheckConstraint(f"via IS NULL OR {check_is_known('via', LinkVia)}", name="via_is_known"),
        CheckConstraint(
            "referrer_host IS NULL OR "
            f"char_length(referrer_host) BETWEEN 1 AND {MAX_REFERRER_HOST}",
            name="referrer_host_fits",
        ),
    )


class MentorProfileShare(Base):
    """One person sharing a mentor's profile link one way on one UTC day
    (decision 346): the database's copy of the client's ``link_shared``.

    The same ``visitor_key`` as a visit, and ``UNIQUE (mentor_user_id, day,
    visitor_key, method)``, so sharing again the same way that day is a no-op.
    ``own`` is whether the mentor shared their own profile, decided by the
    server from the token. Goes with the mentor.
    """

    __tablename__ = "mentor_profile_shares"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("uuid_generate_v7()")
    )
    mentor_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    day: Mapped[datetime.date] = mapped_column(Date, nullable=False)
    visitor_key: Mapped[bytes] = mapped_column(BYTEA, nullable=False)
    signed_in: Mapped[bool] = mapped_column(Boolean, nullable=False)
    method: Mapped[ShareMethod] = mapped_column(str_enum(ShareMethod), nullable=False)
    own: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )

    __table_args__ = (
        UniqueConstraint(
            "mentor_user_id",
            "day",
            "visitor_key",
            "method",
            name="uq_mentor_profile_shares_visitor_day_method",
        ),
        CheckConstraint(
            f"octet_length(visitor_key) = {VISITOR_KEY_BYTES}", name="visitor_key_is_a_digest"
        ),
        CheckConstraint(check_is_known("method", ShareMethod), name="method_is_known"),
        CheckConstraint("signed_in OR NOT own", name="own_is_signed_in"),
    )


class VisitorDayKey(Base):
    """One UTC day's random key for profile link visitor keys (decision 348).

    ``key`` is 32 random bytes, drawn by whichever process asks first that day;
    ``UNIQUE (day)`` makes that get-or-create ``ON CONFLICT (day) DO NOTHING``,
    so every process agrees. A key is deleted once its day is over, after which
    no stored ``visitor_key`` of that day can be linked to anybody. Insert and
    delete only.
    """

    __tablename__ = "visitor_day_keys"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("uuid_generate_v7()")
    )
    day: Mapped[datetime.date] = mapped_column(Date, nullable=False)
    key: Mapped[bytes] = mapped_column(BYTEA, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )

    __table_args__ = (
        UniqueConstraint("day", name="uq_visitor_day_keys_day"),
        CheckConstraint(f"octet_length(key) = {DAY_KEY_BYTES}", name="key_is_32_bytes"),
    )
