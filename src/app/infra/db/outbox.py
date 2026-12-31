"""Queueing a message with the fact that caused it, and draining the queue.

**The enqueue happens inside the caller's transaction, and that is the whole
point.** A session and the intent to tell somebody about it commit together or
neither does, so there is no window where a booking exists and nobody will ever
be told — and no window where somebody is told about a booking that rolled back.

**Sending inline was the alternative and it fails twice.** A booking would block
on a third party, so a slow provider makes a slow checkout; and a crash between
the commit and the send loses the message with nothing recording it was owed.

**The drain is a third sweep beside the other two.** It runs in
`scripts/settle_sessions.py`, which already exists, already has a schedule and
already fails loudly — three sweeps in one job is one place to notice a
failure, where three jobs is three.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from collections.abc import Mapping, Sequence
from contextvars import ContextVar, Token
from typing import Any
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    Uuid,
    and_,
    column,
    delete,
    func,
    literal,
    literal_column,
    not_,
    or_,
    select,
    text,
    true,
    tuple_,
    update,
    values,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.core.errors import ConfigurationError, UpstreamError
from app.domain.analytics_events import MENTOR_COUNTERPARTS, AnalyticsEvent, analytics_event
from app.domain.email_lines import OWNED_BY
from app.domain.enums import SessionParty
from app.domain.member_sync import MemberAudiences
from app.domain.message_emails import MESSAGE_EMAILS
from app.domain.messages import DELETED_PARTY_LABELS, MessageContext
from app.domain.names import addressed_by, joined_name
from app.domain.notifications import Channel, Notification
from app.domain.ports import AnalyticsSink
from app.domain.push import (
    SESSION_PUSHES,
    SessionAlert,
    push_event,
    session_push,
    session_push_spec,
)
from app.domain.sessions import OTHER_SIDE, other_party, role_of
from app.domain.site_requests import INBOX_SETTINGS, request_details, request_title
from app.infra.clients.emailit_audiences import (
    AudienceOutcome,
    AudiencesPort,
    OptOutRestoreFailedError,
)
from app.infra.clients.web_push import TIMEOUT as PUSH_TIMEOUT
from app.infra.clients.web_push import PushOutcome, PushTarget, WebPushPort, fan_out
from app.infra.db.analytics_persons import with_person_properties
from app.infra.db.analytics_scope import sendable
from app.infra.db.chat_store import badge
from app.infra.db.chunks import chunked
from app.infra.db.credit_store import expiring_on
from app.infra.db.email_lines import LineOverrides, load_line_overrides
from app.infra.db.holds import suggestion_reminder_state
from app.infra.db.member_sync import (
    OPTED_OUT,
    OUTSIDE_PRODUCTION,
    SYNC_COUNTS,
    SyncOutcome,
    sync_member,
)
from app.infra.db.mentor_listing import return_reminder_state
from app.infra.db.message_email_content import message_email_values
from app.infra.db.models.platform import OutboxEvent
from app.infra.db.models.push import PushSubscription
from app.infra.db.models.sessions import Session, SessionType
from app.infra.db.models.thank_you_videos import ThankYouVideoInvite
from app.infra.db.models.user import User
from app.infra.db.pending_requests import request_reminder_state
from app.infra.db.predicates import LIVE, erased
from app.infra.db.push_store import forget_gone, subscriptions_for
from app.infra.db.session_answer_rows import answer_previews
from app.infra.db.session_store import is_a_party
from app.infra.db.site_requests import site_request
from app.infra.db.wrap_email_state import entry_email_state
from app.infra.pacing import NO_DEADLINE, Deadline

__all__ = [
    "ERROR_CHARS",
    "MAX_ATTEMPTS",
    "SITE_REQUEST",
    "THANK_YOU_INVITE",
    "collect_queued",
    "deliver",
    "drain",
    "drain_analytics",
    "drain_emailit_tags",
    "drain_member_sync",
    "drain_push",
    "enqueue",
    "enqueue_analytics",
    "enqueue_analytics_each",
    "enqueue_session_analytics",
    "enqueue_tag",
    "enqueue_to_inbox",
    "forget_unsent_about",
    "stop_collecting",
    "tag_lock_key",
    "undelivered",
]

logger = logging.getLogger(__name__)

#: How much of a failure's text a row keeps: a provider can answer with a page.
ERROR_CHARS = 500

#: How many times a message is retried before it is left alone.
#:
#: **Bounded, because an unbounded retry is an outage amplifier**: a provider
#: refusing every request would otherwise be asked again by every row on every
#: sweep, forever. Five hourly attempts spans most of a working day, which is
#: long enough for a transient failure and short enough that a permanent one
#: stops being noise.
#:
#: A row at the limit stays `failed` with its error, so what was owed and never
#: delivered is answerable from the table rather than from a log.
MAX_ATTEMPTS = 5

#: How many to send per sweep. The queue is small and the limit is not about
#: load — it bounds how long one run holds a transaction open, which matters
#: because a slow provider makes every row slow at once.
BATCH = 100

#: What each drain sweeps, **named rather than "everything else"**: a drain
#: that took every row but the push rows read an analytics event as a message,
#: found no recipient and aborted the sweep for everybody (PRD 30).
MESSAGE_CHANNELS = (Channel.EMAIL, Channel.WHATSAPP)
PUSH_CHANNELS = (Channel.PUSH,)
ANALYTICS_CHANNELS = (Channel.ANALYTICS,)
MEMBER_CHANNELS = (Channel.EMAILIT_MEMBER,)
TAG_CHANNELS = (Channel.EMAILIT_TAG,)

#: The `outbox_events.event_type` of a contact tag (`enqueue_tag`).
EMAILIT_TAG_EVENT = "emailit_tag"

#: The `error_detail` of a tag row a later row for its contact and tag decides.
SUPERSEDED = "superseded"

#: `_tag`'s answer for a row whose contact and tag another drain holds, and
#: `_push`'s for one with too little time left: left pending and untouched,
#: never a status written.
HELD = "held"

#: Members synced per hourly `sync-emailit-members` run: each is about six
#: Emailit calls, and the run's deadline stops it sooner if they are slow. 24
#: runs a day are 2,400 members; the backfill's script passes its own limit.
MEMBER_SWEEP = 100

#: The rows this request has queued, when a request is collecting them.
#:
#: **Set per request by the app** (`main.py`), so the response can send what the
#: request owes as soon as it has gone, rather than leaving it to the hourly
#: sweep (owner, 2026-10-09: urgent; a confirmation could arrive an hour late).
#: Unset in jobs and scripts, where `enqueue` behaves exactly as before.
_queued: ContextVar[list[UUID] | None] = ContextVar("outbox_queued", default=None)


def collect_queued() -> tuple[list[UUID], Token[list[UUID] | None]]:
    """Start collecting the rows queued in this context. Returns the list the
    ids will land in, and the token that stops collection."""
    rows: list[UUID] = []
    return rows, _queued.set(rows)


def stop_collecting(token: Token[list[UUID] | None]) -> None:
    _queued.reset(token)


async def enqueue(
    session: AsyncSession,
    notification: Notification | SessionAlert,
    *,
    entity_type: str,
    entity_id: UUID,
    recipient_ids: tuple[UUID, ...],
    channel: Channel = Channel.EMAIL,
    variables: dict[str, Any] | None = None,
) -> None:
    """Record that these people are owed this message. Does not commit.

    One row per recipient rather than one carrying a list, so a send that fails
    for one person is retried for that person — where a single row would have to
    choose between resending to everybody and losing the rest.

    **The recipient is an id, not an address.** The drain resolves it at send
    time, so somebody who changes their email between the enqueue and the send
    is written to at the new one. A stored address would quietly get that wrong,
    and would put a second copy of a contact detail in a table nobody thinks of
    as holding one.
    """
    if not recipient_ids:
        return
    rows = [
        {
            "event_type": notification,
            "entity_type": entity_type,
            "entity_id": entity_id,
            "destination": channel,
            "payload": {"recipient_id": str(recipient_id), **(variables or {})},
        }
        for recipient_id in recipient_ids
    ]
    # A `SessionAlert` is queued with `channel=Channel.PUSH` and rides no email.
    if (
        channel is Channel.EMAIL
        and isinstance(notification, Notification)
        and notification in SESSION_PUSHES
    ):
        rows += await _push_rows(session, notification, entity_id, rows, recipient_ids)
    await _insert(session, rows)


async def enqueue_to_inbox(
    session: AsyncSession, notification: Notification, *, entity_type: str, entity_id: UUID
) -> None:
    """Record that one of the team's inboxes is owed this email. Does not
    commit. No recipient is stored: the drain reads which inbox from what the
    row is about (`_team_email`), so a changed setting reaches a queued row."""
    await _insert(
        session,
        [
            {
                "event_type": notification,
                "entity_type": entity_type,
                "entity_id": entity_id,
                "destination": Channel.EMAIL,
                "payload": {},
            }
        ],
    )


async def enqueue_tag(
    session: AsyncSession,
    *,
    entity_type: str,
    entity_id: UUID,
    recipient_id: UUID,
    tag: str,
    remove: bool = False,
) -> None:
    """Record that this person's Emailit contact is owed ``tag``, or with
    ``remove`` its removal (decision 372). Does not commit: queued in the
    transaction of the fact that earns or loses it, so it is owed once. The
    recipient is an id, as in `enqueue`.

    **Stamped when written** (`clock_timestamp()`, not the transaction's
    start), so a removal that waited on the invite's lock for an add to
    commit is still later than that add: the drain goes by this order.
    """
    payload: dict[str, Any] = {"recipient_id": str(recipient_id), "tag": tag}
    if remove:
        payload["remove"] = True
    await _insert(
        session,
        [
            {
                "event_type": EMAILIT_TAG_EVENT,
                "entity_type": entity_type,
                "entity_id": entity_id,
                "destination": Channel.EMAILIT_TAG,
                "payload": payload,
                "created_at": func.clock_timestamp(),
            }
        ],
    )


async def _insert(session: AsyncSession, rows: list[dict[str, Any]]) -> None:
    """Write ``rows``, and hand their ids to the request collecting them."""
    statement = insert(OutboxEvent).values(rows)
    # **A reminder queued twice is an identical email a mentor did not need**,
    # and QStash retries by design — so a second enqueue for the same session
    # and kind is a no-op rather than an error. **No conflict target is named**
    # (`index_where` alone is ignored), so any unique violation is a no-op; the
    # only unique index here is `uq_outbox_events_reminder`, partial on `kind`.
    inserted = await session.execute(
        statement.on_conflict_do_nothing(index_where=text("payload ? 'kind'")).returning(
            OutboxEvent.id
        )
    )
    collecting = _queued.get()
    if collecting is not None:
        collecting.extend(inserted.scalars().all())


async def enqueue_analytics(
    session: AsyncSession,
    event: AnalyticsEvent,
    user_id: UUID,
    properties: Mapping[str, object],
    *,
    at: dt.datetime,
) -> None:
    """Record that this event happened, for the analytics drain. Does not commit.
    :func:`enqueue_analytics_each` for one, so the skip below is written once."""
    await enqueue_analytics_each(session, event, [(user_id, properties)], at=at)


async def enqueue_analytics_each(
    session: AsyncSession,
    event: AnalyticsEvent,
    facts: Sequence[tuple[UUID, Mapping[str, object]]],
    *,
    at: dt.datetime,
) -> None:
    """One `event` per ``(user_id, properties)``, all at ``at``. Does not commit.

    In the caller's transaction, like `enqueue`, so the event exists exactly
    when the fact it reports does. The payload is the event as the vendor's
    batch takes it (`analytics_event`), so the drain sends it as stored.

    **An internal or deleted account's event is never written** (PRD 30):
    `analytics_scope.sendable` filters the insert itself, the rule the
    backfill reads too, so the two can never disagree about who is left out. A statement per chunk,
    not per event, so the 1st's grant to every mentee stays a few round trips.
    """
    for chunk in chunked(facts):
        rows = values(column("user_id", Uuid), column("payload", JSONB), name="facts").data(
            [
                (user_id, analytics_event(event, user_id=user_id, at=at, properties=properties))
                for user_id, properties in chunk
            ]
        )
        await session.execute(
            insert(OutboxEvent).from_select(
                ["event_type", "entity_type", "entity_id", "destination", "payload"],
                select(
                    literal(event.value),
                    literal("user"),
                    rows.c.user_id,
                    literal(Channel.ANALYTICS.value),
                    rows.c.payload,
                )
                .join(User, User.id == rows.c.user_id)
                .where(sendable(User)),
            )
        )


async def enqueue_session_analytics(
    session: AsyncSession,
    event: AnalyticsEvent,
    facts: Sequence[tuple[UUID, UUID, Mapping[str, object]]],
    *,
    at: dt.datetime,
) -> None:
    """``event`` about each ``(mentee_id, mentor_id, properties)``'s mentee and,
    when it has one (`MENTOR_COUNTERPARTS`, decision 337), its counterpart about
    the mentor with the same properties. Each side is skipped on its own when
    that person is internal. Does not commit."""
    await enqueue_analytics_each(
        session, event, [(mentee, properties) for mentee, _, properties in facts], at=at
    )
    if (counterpart := MENTOR_COUNTERPARTS.get(event)) is not None:
        await enqueue_analytics_each(
            session, counterpart, [(mentor, properties) for _, mentor, properties in facts], at=at
        )


async def forget_unsent_about(session: AsyncSession, user_id: UUID) -> None:
    """Drop what is queued about this person and not yet sent: analytics
    events (decision 328) and Emailit member syncs (decision 377). Does not
    commit. The account purge's, so nothing about an erased person leaves
    later; what was sent already is the vendor's to erase."""
    await session.execute(
        delete(OutboxEvent).where(
            OutboxEvent.entity_type == "user",
            OutboxEvent.entity_id == user_id,
            OutboxEvent.destination.in_(ANALYTICS_CHANNELS + MEMBER_CHANNELS),
            OutboxEvent.status == "pending",
        )
    )


async def _push_rows(
    session: AsyncSession,
    notification: Notification,
    session_id: UUID,
    rows: list[dict[str, Any]],
    recipient_ids: tuple[UUID, ...],
) -> list[dict[str, Any]]:
    """**A push row beside the email, for whoever it pushes and who has a
    browser** (decision 312): same event, one row per channel so each is sent
    and recorded on its own. Nobody subscribed, no row; nor for the party the
    push skips (`session_push_spec`), such as the mentee who just booked."""
    found = (
        await session.execute(
            select(Session.mentor_id, Session.rescheduled_from_session_id).where(
                Session.id == session_id
            )
        )
    ).one_or_none()
    if found is None:  # pragma: no cover - the row is written with the session
        return []
    browsers = set(
        await session.scalars(
            select(PushSubscription.user_id).where(PushSubscription.user_id.in_(recipient_ids))
        )
    )
    return [
        row | {"destination": Channel.PUSH}
        for row, recipient_id in zip(rows, recipient_ids, strict=True)
        if recipient_id in browsers
        and session_push_spec(
            notification,
            recipient_role=role_of(mentor_id=found.mentor_id, actor_id=recipient_id),
            moved=found.rescheduled_from_session_id is not None,
        )
        is not None
    ]


async def drain(
    session: AsyncSession,
    *,
    notifier: Any,
    now: dt.datetime,
    settings: Settings | None = None,
    entity_id: UUID | None = None,
    kind: str | None = None,
    ids: Sequence[UUID] | None = None,
    deadline: Deadline = NO_DEADLINE,
) -> dict[str, int]:
    """Send what is pending. Returns counts by outcome. Does not commit.

    A row ``deadline`` leaves no time for stays pending, no attempt spent; the
    other drains here do the same.

    ``entity_id`` and ``kind`` narrow it to one message's rows (Codex on #397):
    the reminder callback sends the reminder it just queued, when it is due,
    rather than leaving it for the hourly sweep. Everything else is the sweep's.

    **Each row is attempted once per sweep and its outcome recorded**, so a
    provider that is down costs one attempt per message per hour rather than a
    retry storm. `attempts` is incremented whatever happens, which is what makes
    `MAX_ATTEMPTS` a bound rather than a suggestion.

    **A recipient with no address is `skipped`, not `failed`.** The two are
    different questions: failed means we tried and the provider said no, skipped
    means there was never anywhere to send it. Conflating them would make the
    retry count meaningless and would hide a data problem inside a delivery one
    — which matters right now, because WhatsApp can reach nobody until the
    `phone_*` columns exist.
    """
    pending = await _pending(session, MESSAGE_CHANNELS, entity_id=entity_id, kind=kind, ids=ids)
    settings = settings or get_settings()
    # Admins' wording, once per sweep (decision 318), not once per message.
    overrides = await load_line_overrides(session) if pending else {}

    counts = {"sent": 0, "failed": 0, "skipped": 0}
    for row in pending:
        if deadline.stops("the email drain"):
            break
        check = STILL_DUE.get(Notification(str(row["event_type"])))
        state = await _state(session, row, now)
        if state == "stale":
            await _finish(session, row["id"], "skipped", row["attempts"], "superseded")
            counts["skipped"] += 1
            continue
        if state == "wait":
            # Still true, not yet due in the recipient's current zone: left
            # pending, attempts untouched, for a later run.
            continue
        try:
            addressed = await _addressed(session, row, settings, overrides)
        except Superseded:
            await _finish(session, row["id"], "skipped", row["attempts"], "superseded")
            counts["skipped"] += 1
            continue
        except Exception as exc:
            await _finish(session, row["id"], "failed", row["attempts"], str(exc))
            counts["failed"] += 1
            continue
        if addressed is None:
            await _finish(session, row["id"], "skipped", row["attempts"], "no address")
            counts["skipped"] += 1
            continue
        address, context = addressed
        try:
            # In a thread: a provider call blocks, and the reminder callback
            # runs this inside a request on the event loop.
            await asyncio.to_thread(
                notifier.send,
                notification=Notification(str(row["event_type"])),
                channel=Channel(str(row["destination"])),
                to=address,
                # **The context, not the values.** Which template this message
                # uses is a fact about the channel, so what it declares is too —
                # and a notifier with no templates must not need one looked up
                # on its behalf. The adapter builds what it asked for.
                context=context,
                # **The row's own id is the idempotency key.** It is a UUID that
                # exists exactly once per message per recipient, so a retry
                # after a timeout replays the provider's answer rather than
                # sending twice — which is the failure this whole table would
                # otherwise be blamed for.
                idempotency_key=str(row["id"]),
            )
        except ConfigurationError as exc:
            if check is None:
                await _finish(session, row["id"], "failed", row["attempts"], str(exc))
                counts["failed"] += 1
                continue
            # **No template mapped yet, on a message re-checked at send time**:
            # left pending with no attempt counted, so it goes out once the
            # operator maps one rather than failing for good meanwhile. Safe
            # only because `STILL_DUE` runs first on every sweep and drops it
            # once it stops being true; a message without that check would go
            # out late, so it keeps the bounded retry above.
            logger.warning("outbox row waits for configuration: %s", exc)
            continue
        except Exception as exc:
            await _finish(session, row["id"], "failed", row["attempts"], str(exc))
            counts["failed"] += 1
        else:
            await _finish(session, row["id"], "sent", row["attempts"], None, sent_at=now)
            counts["sent"] += 1
    return counts


async def drain_push(
    session: AsyncSession,
    *,
    web_push: WebPushPort,
    now: dt.datetime,
    entity_id: UUID | None = None,
    kind: str | None = None,
    ids: Sequence[UUID] | None = None,
    deadline: Deadline = NO_DEADLINE,
) -> dict[str, int]:
    """Send the pending push rows (decision 312). Counts by outcome. Does not
    commit. Narrowed like `drain`; only `PUSH_CHANNELS` rows.

    **One attempt each**, never retried: a push is about now, and a retry an
    hour later would alert again the browsers that already had it. `STILL_DUE`
    applies as it does to the email. A row older than its push's `ttl` is
    skipped as `expired`, so a "starting soon" never arrives after the start.
    Sent if any browser took it; browsers whose service says gone are forgotten.
    """
    counts = {"sent": 0, "failed": 0, "skipped": 0}
    for row in await _pending(session, PUSH_CHANNELS, entity_id=entity_id, kind=kind, ids=ids):
        if deadline.stops("the push drain"):
            break
        state = await _state(session, row, now)
        if state == "wait":
            continue
        status, why = (
            ("skipped", "superseded")
            if state == "stale"
            else await _push(session, row, web_push, now, deadline)
        )
        if status == HELD:
            continue
        await _finish(
            session,
            row["id"],
            status,
            row["attempts"],
            why,
            sent_at=now if status == "sent" else None,
            final=True,
        )
        counts[status] += 1
    return counts


async def drain_analytics(
    session: AsyncSession,
    *,
    sink: AnalyticsSink,
    now: dt.datetime,
    max_batches: int = 10,
    deadline: Deadline = NO_DEADLINE,
) -> dict[str, int]:
    """Send the pending analytics events, oldest first, `BATCH` to a request.
    Counts by outcome. Does not commit.

    **One request per batch, so a batch succeeds or fails whole**: every row
    in it is `sent`, or counts an attempt under `MAX_ATTEMPTS` and keeps the
    error, as a message does. A refused batch ends the run, so a vendor that
    is down is asked once an hour, not `max_batches` times. ``max_batches``
    bounds how long the run holds its row locks.
    """
    counts = {"sent": 0, "failed": 0}
    for _ in range(max_batches):
        if deadline.stops("the analytics drain"):
            break
        rows = await _pending(session, ANALYTICS_CHANNELS, entity_id=None, kind=None, ids=None)
        if not rows:
            break
        try:
            # Each event's person (decision 340), read once for the batch: part
            # of the send, so its failure fails the batch. In a savepoint, so a
            # failed read leaves the transaction able to record that.
            async with session.begin_nested():
                events = await with_person_properties(session, [r["payload"] for r in rows])
            # Each event's `uuid` is its row id, so a batch resent after a lost
            # answer is a duplicate PostHog drops (decision 137): "Events that
            # share the same uuid, event name, timestamp, and distinct_id are
            # treated as duplicates" (https://posthog.com/docs/data/events,
            # "Event deduplication"; /api/capture does not list the field).
            events = [{**e, "uuid": str(row["id"])} for e, row in zip(events, rows, strict=True)]
            await asyncio.to_thread(sink.capture, events)
        except Exception as exc:
            for row in rows:
                await _finish(session, row["id"], "failed", row["attempts"], str(exc))
            counts["failed"] += len(rows)
            break
        for row in rows:
            await _finish(session, row["id"], "sent", row["attempts"], None, sent_at=now)
        counts["sent"] += len(rows)
        if len(rows) < BATCH:
            break
    return counts


async def drain_member_sync(
    session: AsyncSession,
    *,
    audiences: AudiencesPort,
    targets: MemberAudiences,
    now: dt.datetime,
    limit: int = MEMBER_SWEEP,
    deadline: Deadline = NO_DEADLINE,
) -> dict[str, int]:
    """Bring each queued member's Emailit contact up to date (decision 377),
    oldest first. Counts by outcome. Does not commit.

    **One member at a time**, each its own row, so a refusal is retried for
    that member under `MAX_ATTEMPTS` and the rest go on. An opt-out Emailit
    undid and that could not be put back is **final, not retried**: a retry
    would read the member as subscribed and never know; a person restores it.

    At most ``limit`` members, and none started after ``deadline``, whose
    budget already leaves room for the one in flight: what is left waits for
    the next sweep.
    """
    counts = dict.fromkeys(SYNC_COUNTS, 0)
    while limit > 0:
        rows = await _pending(
            session, MEMBER_CHANNELS, entity_id=None, kind=None, ids=None, limit=min(limit, BATCH)
        )
        limit -= len(rows)
        for row in rows:
            if not deadline.allows():
                return counts
            user_id = row["entity_id"]
            try:
                outcome = await sync_member(session, user_id, audiences=audiences, targets=targets)
            except OptOutRestoreFailedError as exc:
                logger.error("emailit opt-out to restore by hand for user %s", user_id)
                await _finish(session, row["id"], "failed", row["attempts"], str(exc), final=True)
                counts["failed"] += 1
                continue
            except UpstreamError as exc:
                await _finish(session, row["id"], "failed", row["attempts"], str(exc))
                counts["failed"] += 1
                continue
            # An opt-out or a guarded skip is recorded, so the reconcile reads
            # it as settled.
            status = "sent" if outcome in (SyncOutcome.SYNCED, SyncOutcome.REMOVED) else "skipped"
            detail = _SKIP_DETAILS.get(outcome)
            await _finish(session, row["id"], status, row["attempts"], detail, sent_at=now)
            counts[outcome] += 1
        # A refused row is pending again, and the next read would take it
        # straight back: what is left waits for the next sweep.
        if len(rows) < BATCH or counts["failed"]:
            break
    return counts


async def drain_emailit_tags(
    session: AsyncSession,
    *,
    audiences: AudiencesPort,
    now: dt.datetime,
    ids: Sequence[UUID] | None = None,
    deadline: Deadline = NO_DEADLINE,
) -> dict[str, int]:
    """Add or remove the queued contact tags (decision 372), oldest first.
    Counts by outcome. Does not commit. Narrowed to ``ids`` like `drain`; only
    `TAG_CHANNELS` rows.

    **The latest row for a contact and tag wins**: a row with a later one for
    the same recipient and tag, pending or sent, is `skipped` as `SUPERSEDED`,
    so an add retried after the removal that followed it cannot put the tag
    back. A later row that ended skipped or failed changed nothing at Emailit,
    so it decides nothing either.

    **One drain at a time per contact and tag** (`_claim`): a row whose contact
    and tag another drain holds is left pending, no attempt spent, for the next
    sweep, so a request's send and the sweep's can never reach Emailit out of
    order. The check above is made once the claim is held.

    **Any failure is that row's**, retried by the next sweep under
    `MAX_ATTEMPTS` as a message is, so one bad row never stops the rest. **No
    contact at Emailit is final** (`AudienceOutcome.NO_CONTACT`, `skipped`): no
    retry can create the contact, and a tag only matters to an automation the
    contact is in; `undelivered` counts an add's for the alert. A recipient no
    longer live is skipped like a message's, except that a removal still
    reaches a soft-deleted one until the purge. Logs carry the entity id, never
    the address.
    """
    counts = {"sent": 0, "skipped": 0, "failed": 0}
    for row in await _pending(session, TAG_CHANNELS, entity_id=None, kind=None, ids=ids):
        if deadline.stops("the tag drain"):
            break
        try:
            status, why = await _tag(session, row, audiences)
        except Exception as exc:
            status, why = "failed", str(exc)[:ERROR_CHARS]
        extra = {"entity_id": str(row["entity_id"]), "outcome": status, "reason": why}
        if status == HELD:
            logger.info("emailit tag held by another drain", extra=extra)
            continue
        if why == SUPERSEDED:
            logger.info("emailit tag superseded", extra=extra)
        elif status != "sent":
            logger.warning(
                "emailit tag not removed" if _removes(row) else "emailit tag not added",
                extra=extra,
            )
        await _finish(
            session, row["id"], status, row["attempts"], why, sent_at=now if why is None else None
        )
        counts[status] += 1
    return counts


def tag_lock_key(recipient: UUID, tag: str) -> str:
    """What `_claim` locks for one contact and tag, hashed by the database."""
    return f"emailit_tag:{recipient}:{tag}"


async def _claim(session: AsyncSession, recipient: UUID, tag: str) -> bool:
    """Hold this contact and tag until the drain commits, or ``False`` if
    another drain holds it. **The try form, never a wait**: one drain holds
    several contacts at once, in its own order, so waiting could deadlock."""
    key = func.hashtextextended(tag_lock_key(recipient, tag), 0)
    return bool(await session.scalar(select(func.pg_try_advisory_xact_lock(key))))


def _removes(row: Any) -> bool:
    """Whether a tag row removes its tag rather than adding it."""
    return row["payload"].get("remove") is True


async def _tag(session: AsyncSession, row: Any, audiences: AudiencesPort) -> tuple[str, str | None]:
    """Add or remove one row's tag at its recipient: the outcome and why, or
    `HELD` with the row left as it was."""
    recipient = UUID(str(row["payload"]["recipient_id"]))
    tag = str(row["payload"]["tag"])
    if not await _claim(session, recipient, tag):
        return HELD, None
    if await _superseded(session, row, recipient, tag):
        return "skipped", SUPERSEDED
    address = await _address_for(session, recipient, Channel.EMAIL, live_only=not _removes(row))
    if address is None:
        return "skipped", "no address"
    if _removes(row):
        call, done = audiences.untag_contact, AudienceOutcome.REMOVED
    else:
        call, done = audiences.tag_contact, AudienceOutcome.ADDED
    outcome = await asyncio.to_thread(call, address, [tag])
    if outcome is done:
        return "sent", None
    return "skipped", outcome.value


def _payload_text(key: str) -> ColumnElement[Any]:
    """``payload ->> 'key'`` with the key a literal, as `ix_outbox_events_tag_contact`
    is written, so even a generic plan matches the index."""
    return OutboxEvent.payload.op("->>")(literal_column(f"'{key}'"))


async def _superseded(session: AsyncSession, row: Any, recipient: UUID, tag: str) -> bool:
    """Whether a later tag row, pending or sent, exists for this recipient and
    tag: that row decides the contact's tag, not this one."""
    later = await session.scalar(
        select(OutboxEvent.id)
        .where(
            # A literal, so the index's partial predicate is implied.
            OutboxEvent.destination == literal_column(f"'{Channel.EMAILIT_TAG.value}'"),
            _payload_text("recipient_id") == str(recipient),
            _payload_text("tag") == tag,
            OutboxEvent.status.in_(("pending", "sent")),
            tuple_(OutboxEvent.created_at, OutboxEvent.id) > tuple_(row["created_at"], row["id"]),
        )
        .limit(1)
    )
    return later is not None


def undelivered() -> ColumnElement[bool]:
    """Outbox rows that did not reach anybody and will not: `failed`, and a
    tag Emailit had no contact for, which is final and otherwise silent. The
    admin delivery alert counts these (decision 372)."""
    return or_(
        OutboxEvent.status == "failed",
        and_(
            OutboxEvent.destination.in_(TAG_CHANNELS),
            OutboxEvent.status == "skipped",
            OutboxEvent.error_detail == AudienceOutcome.NO_CONTACT.value,
            # No contact holds no tag: a removal is done, not owed.
            _payload_text("remove").is_distinct_from("true"),
        ),
    )


#: The `error_detail` a skipped member sync is recorded with, by outcome.
_SKIP_DETAILS = {
    SyncOutcome.OPTED_OUT: OPTED_OUT,
    SyncOutcome.OUTSIDE_PRODUCTION: OUTSIDE_PRODUCTION,
}


async def _push(
    session: AsyncSession, row: Any, web_push: WebPushPort, now: dt.datetime, deadline: Deadline
) -> tuple[str, str | None]:
    """Push one row's event to its recipient's browsers: the outcome and why,
    or `HELD` when there is no time to try them all, since they go in turn."""
    recipient = UUID(str(row["payload"]["recipient_id"]))
    found = (
        await session.execute(
            select(Session.mentor_id, Session.mentee_id, Session.rescheduled_from_session_id).where(
                Session.id == row["entity_id"]
            )
        )
    ).one_or_none()
    if found is None:  # pragma: no cover - the row is written with the session
        return "skipped", "no session"
    other, other_role = other_party(
        mentor_id=found.mentor_id, mentee_id=found.mentee_id, actor_id=recipient
    )
    role = OTHER_SIDE[other_role]
    notification = push_event(str(row["event_type"]))
    spec = session_push_spec(
        notification,
        recipient_role=role,
        moved=found.rescheduled_from_session_id is not None,
    )
    if spec is None:  # pragma: no cover - `_push_rows` queues none
        return "skipped", "not pushed"
    # **What is left of its life**, checked before any other read and sent as
    # the push's `TTL`, so a late send also expires on time at the service.
    left = spec.ttl - (now - row["created_at"])
    if left <= dt.timedelta(0):
        return "skipped", "expired"
    browsers = await subscriptions_for(session, recipient)
    if not browsers:
        return "skipped", "no browser"
    if not deadline.allows(len(browsers) * float(PUSH_TIMEOUT.read or 0.0)):
        return HELD, None
    named = (await _names_for(session, (other,))).get(other)
    push = session_push(
        spec,
        notification=notification,
        session_id=row["entity_id"],
        # A party who has since left is "your mentor", as in the email (#288).
        other_name=(
            addressed_by(named[2], named[0] or None)
            if named is not None
            else DELETED_PARTY_LABELS[other_role]
        ),
        badge=await badge(session, recipient),
        ttl=left,
    )
    targets = [PushTarget(b.endpoint, b.p256dh, b.auth) for b in browsers]
    outcomes = await asyncio.to_thread(fan_out, web_push, targets, push)
    await forget_gone(session, [b.id for b in browsers], outcomes)
    if PushOutcome.DELIVERED in outcomes:
        return "sent", None
    if all(outcome is PushOutcome.GONE for outcome in outcomes):
        return "skipped", "gone"
    return "failed", "no push service took it"


async def _pending(
    session: AsyncSession,
    destinations: tuple[Channel, ...],
    *,
    entity_id: UUID | None,
    kind: str | None,
    ids: Sequence[UUID] | None,
    limit: int = BATCH,
) -> Sequence[Any]:
    """The pending rows of one drain: those bound for its ``destinations``."""
    return (
        (
            await session.execute(
                select(
                    OutboxEvent.id,
                    OutboxEvent.event_type,
                    OutboxEvent.destination,
                    OutboxEvent.payload,
                    OutboxEvent.attempts,
                    # **Needed to load the context the variables come from.**
                    # A message is about something, and until now the drain did
                    # not have to know what.
                    OutboxEvent.entity_type,
                    OutboxEvent.entity_id,
                    # A push expires (`drain_push`).
                    OutboxEvent.created_at,
                )
                .where(
                    OutboxEvent.status == "pending",
                    OutboxEvent.attempts < MAX_ATTEMPTS,
                    OutboxEvent.destination.in_(destinations),
                    OutboxEvent.entity_id == entity_id if entity_id is not None else true(),
                    OutboxEvent.payload["kind"].astext == kind if kind is not None else true(),
                    OutboxEvent.id.in_(ids) if ids is not None else true(),
                )
                # The id breaks a tie, so rows written together keep one order.
                .order_by(OutboxEvent.created_at, OutboxEvent.id)
                .limit(limit)
                # **Skip-locked**, so two sweeps overlapping send each message
                # once between them rather than both sending all of them. The
                # schedule makes that unlikely and a retry after a slow run
                # makes it possible, and a duplicate here is a duplicate in
                # somebody's inbox.
                .with_for_update(skip_locked=True)
            )
        )
        .mappings()
        .all()
    )


async def _state(session: AsyncSession, row: Any, now: dt.datetime) -> str:
    """`due`, or what `STILL_DUE` says of a message whose truth can lapse. A
    push row may be a `SessionAlert` (decision 392), which nothing lapses."""
    event = push_event(str(row["event_type"]))
    check = STILL_DUE.get(event) if isinstance(event, Notification) else None
    if check is None:
        return "due"
    return str(await check(session, row["entity_id"], dict(row["payload"]), now))


#: Messages whose truth can lapse while they wait to be sent, and how to ask.
#:
#: **Checked at send time**, because a row queued now can be retried an hour
#: later: a return reminder for a mentor who has since resumed, set a new date
#: or changed zone would be a false or early instruction. Every other message is
#: about something that already happened and stays true. `stale` is skipped,
#: not failed (nothing went wrong); `wait` stays pending. A member here also
#: waits, uncounted, for a template the operator has not mapped (`drain`).
STILL_DUE = {
    Notification.MENTOR_RETURN_REMINDER: return_reminder_state,
    # The offer may be booked, or its hold lapsed, before the drain reaches it —
    # and a suggestion queued before its template id was set must not go out
    # once there is nothing left to book.
    Notification.SESSION_TIME_SUGGESTED: suggestion_reminder_state,
    Notification.SESSION_SUGGESTION_REMINDER: suggestion_reminder_state,
    # A mentee's nudge (decision 294): not once the mentor has answered.
    Notification.MENTEE_REQUEST_REMINDER: request_reminder_state,
    # Decision 379: not once the edition stops sending, or the mentor is no
    # longer owed it (gone, unapproved, unsubscribed, or with a letter that no
    # longer shows).
    Notification.WRAP_PLATFORM_INVITE: entry_email_state,
    Notification.WRAP_PLATFORM_REMINDER: entry_email_state,
    Notification.WRAP_LETTER_READY: entry_email_state,
}


class Superseded(Exception):  # noqa: N818 - a reason not to send, not an error
    """What the message would say stopped being true while it waited.

    Raised while building the context, from the same read that fills it, so
    there is no gap between deciding to send and what the email says.
    """


async def _finish(
    session: AsyncSession,
    event_id: UUID,
    status: str,
    attempts: int,
    error: str | None,
    *,
    sent_at: dt.datetime | None = None,
    final: bool = False,
) -> None:
    """Record the outcome and count the attempt.

    A `failed` row goes back to `pending` unless it has run out of attempts, so
    the next sweep picks it up — and stays `failed` when it has, which is what
    makes the table answerable for what was never delivered. A `final` row (a
    push) has one attempt.
    """
    exhausted = status == "failed" and (final or attempts + 1 >= MAX_ATTEMPTS)
    await session.execute(
        update(OutboxEvent)
        .where(OutboxEvent.id == event_id)
        .values(
            status="pending" if status == "failed" and not exhausted else status,
            attempts=attempts + 1,
            error_detail=None if error is None else error[:ERROR_CHARS],
            sent_at=sent_at,
        )
    )


#: Payload keys that name rows rather than carry words for the template.
CARRIED_IDS = frozenset({"recipient_id", "message_ids"})


async def _addressed(
    session: AsyncSession, row: Any, settings: Settings, overrides: LineOverrides
) -> tuple[str, MessageContext] | None:
    """Where this row's message goes and what it says, or ``None`` when there is
    nowhere to send it. A site form goes to an inbox; all else, to a person."""
    if str(row["entity_type"]) == SITE_REQUEST:
        return await _team_email(session, row, settings)
    recipient = UUID(str(row["payload"]["recipient_id"]))
    address = await _address_for(session, recipient, Channel(str(row["destination"])))
    if address is None:
        return None
    return address, await _context_for(session, row, recipient, settings, overrides)


async def _context_for(
    session: AsyncSession,
    row: Any,
    recipient: UUID,
    settings: Settings,
    overrides: LineOverrides,
) -> MessageContext:
    """Everything the resolvers may read, loaded by what the message is about.

    **Keyed on `entity_type`.** A session message loads a session and both
    parties; a message about a mentor's application or their calendar has no
    session at all, and asking for `sessionDate` on one of those is a template
    pointed at the wrong message — which `build_variables` refuses by name.
    """
    people = await _names_for(session, (recipient,))
    nobody = ("", "UTC", None)
    payload = dict(row["payload"])
    extras = {str(key): str(value) for key, value in payload.items() if key not in CARRIED_IDS}
    notification = Notification(str(row["event_type"]))
    if notification in MESSAGE_EMAILS:
        # Read from the messages at send time, and not sent once they are all
        # read, or any deleted, since it was queued (decision 303).
        values = await message_email_values(
            session, notification, recipient, payload.get("message_ids") or ()
        )
        if values is None:
            raise Superseded
        extras |= values
    base = {
        "recipient_name": people.get(recipient, nobody)[0],
        "recipient_timezone": people.get(recipient, nobody)[1],
        "recipient_first_name": people.get(recipient, nobody)[2],
        "app_base_url": settings.app_base_url or "",
        "extras": extras,
        "notification": notification,
        "line_overrides": overrides.get(str(notification), {}),
    }

    if str(row["entity_type"]) == "mentor_profile":
        # The profile is the mentor's: the return reminder goes to them, and an
        # application notice to the admins deciding it, both naming the mentor.
        # A deleted applicant reads as "your mentor", as a session party does.
        named = _party_name(
            await _names_for(session, (row["entity_id"],)), row["entity_id"], SessionParty.MENTOR
        )
        # The mentor is the recipient of their own reminder, not of the notice
        # the admins get.
        base["recipient_role"] = SessionParty.MENTOR if recipient == row["entity_id"] else ""
        return MessageContext(mentor_name=named, mentee_name="", **base)  # type: ignore[arg-type]
    if str(row["entity_type"]) == THANK_YOU_INVITE:
        return await _thank_you_context(session, row["entity_id"], base)
    if str(row["entity_type"]) != "session":
        if row["event_type"] == Notification.CREDITS_EXPIRING and extras.get("expires_at"):
            left = await expiring_on(
                session,
                row["entity_id"],
                dt.datetime.fromisoformat(extras["expires_at"]),
                # The send's own moment, not the drain's start: a run that began
                # before the expiry must not count credits that lapsed mid-run.
                now=dt.datetime.now(dt.UTC),
            )
            if left == 0:
                # All spent since the sweep queued it: nothing is expiring.
                raise Superseded
            extras["credit_count"] = str(left)
        return MessageContext(mentor_name="", mentee_name="", **base)  # type: ignore[arg-type]

    found = (
        (
            await session.execute(
                select(
                    Session.id,
                    Session.mentor_id,
                    Session.mentee_id,
                    Session.starts_at,
                    Session.topic,
                    Session.booking_message,
                    Session.meeting_provider,
                    Session.respond_by,
                    Session.duration_minutes,
                    # The offering's current name, retired or not, as #185 and
                    # the session read do: the subject when no topic was written.
                    SessionType.name.label("session_type_name"),
                )
                .outerjoin(SessionType, SessionType.id == Session.session_type_id)
                .where(Session.id == row["entity_id"])
            )
        )
        .mappings()
        .one_or_none()
    )
    if found is None:  # pragma: no cover - the row is written with the session
        return MessageContext(mentor_name="", mentee_name="", **base)  # type: ignore[arg-type]

    parties = await _names_for(session, (found["mentor_id"], found["mentee_id"], recipient))
    # Decision 334: the count the session page's preview shows, never the
    # answers, read only for the mentor, whose questions they are.
    if notification in OWNED_BY["answeredQuestions"] and recipient == found["mentor_id"]:
        previews = await answer_previews(session, [found["id"]], is_a_party(recipient))
        extras["answered_questions"] = str(previews.get(found["id"], {}).get("count", 0))
    return MessageContext(
        recipient_name=parties.get(recipient, nobody)[0],
        recipient_timezone=parties.get(recipient, nobody)[1],
        recipient_first_name=parties.get(recipient, nobody)[2],
        mentor_name=_party_name(parties, found["mentor_id"], SessionParty.MENTOR),
        mentee_name=_party_name(parties, found["mentee_id"], SessionParty.MENTEE),
        starts_at=found["starts_at"],
        topic=found["topic"],
        session_type_name=found["session_type_name"],
        detail=found["booking_message"],
        venue=VENUE_LABELS.get(str(found["meeting_provider"] or "")),
        respond_by=found["respond_by"],
        duration_minutes=found["duration_minutes"],
        session_id=str(found["id"]),
        app_base_url=settings.app_base_url or "",
        extras=extras,
        notification=notification,
        line_overrides=overrides.get(str(notification), {}),
        # A recipient who is neither party (an admin's copy) has no side.
        recipient_role=(
            role_of(mentor_id=found["mentor_id"], actor_id=recipient)
            if recipient in (found["mentor_id"], found["mentee_id"])
            else ""
        ),
    )


#: The outbox's name for a form from the public site (PRD 36). Its email goes to
#: one of the team's inboxes, so its row names no recipient.
SITE_REQUEST = "site_request"


async def _team_email(
    session: AsyncSession, row: Any, settings: Settings
) -> tuple[str, MessageContext] | None:
    """A site form as the team reads it: the inbox its kind belongs to and its
    answers, read at send time; the form gone is `Superseded`."""
    found = await site_request(session, row["entity_id"])
    if found is None:
        raise Superseded
    kind, payload = found
    inbox: str | None = getattr(settings, INBOX_SETTINGS[kind])
    if inbox is None:
        return None
    return inbox, MessageContext(
        recipient_name="",
        recipient_timezone="UTC",
        mentor_name="",
        mentee_name="",
        app_base_url=settings.app_base_url or "",
        notification=Notification(str(row["event_type"])),
        extras={
            "request_title": request_title(kind, payload),
            "request_details": request_details(payload),
        },
    )


#: The outbox's name for a thank-you invite (decision 372).
THANK_YOU_INVITE = "thank_you_video_invite"


async def _thank_you_context(
    session: AsyncSession, invite_id: UUID, base: dict[str, Any]
) -> MessageContext:
    """A thank-you clip as its reviewer reads about it: both names and the
    clip's length, read at send time; the invite gone is `Superseded`."""
    found = (
        await session.execute(
            select(
                ThankYouVideoInvite.mentee_id,
                ThankYouVideoInvite.mentor_id,
                ThankYouVideoInvite.duration_seconds,
            ).where(ThankYouVideoInvite.id == invite_id)
        )
    ).one_or_none()
    if found is None:
        raise Superseded
    mentee_id, mentor_id, seconds = found
    people = await _names_for(session, (mentee_id, mentor_id))
    base["extras"] |= {"invite_id": str(invite_id), "clip_seconds": str(seconds or "")}
    return MessageContext(
        mentor_name=_party_name(people, mentor_id, SessionParty.MENTOR),
        mentee_name=_party_name(people, mentee_id, SessionParty.MENTEE),
        **base,
    )


#: What a mentee reads where the column says `google_meet`.
#:
#: **A label, never a URL.** `location` in a template is where the session
#: happens, and putting the meeting link there would hand the room out days
#: early — which the join window exists to prevent.
VENUE_LABELS = {
    "google_meet": "Google Meet",
    "daily": "EduFurther video",
    "zoom": "Zoom",
    "custom": "A link your mentor will share",
}


def _party_name(
    people: dict[UUID, tuple[str, str, str | None]], user_id: UUID, role: SessionParty
) -> str:
    """A session party's name, or "your mentor" / "your mentee" once they are gone.

    Absent from ``people`` means `_names_for` did not see them live: the account
    was deleted after the message was queued (#288). The message still goes to
    the recipient; it just names nobody who left.
    """
    found = people.get(user_id)
    return found[0] if found is not None else DELETED_PARTY_LABELS[role]


async def _names_for(
    session: AsyncSession, user_ids: tuple[UUID, ...]
) -> dict[UUID, tuple[str, str, str | None]]:
    """Display name, timezone and first name for each **live** person, in one statement.

    Through `LIVE`, like every other read of a person's identity (#212, #288):
    names are read when the outbox drains, which can be after an account was
    deleted, so a deleted person is simply absent here.
    """
    rows = (
        await session.execute(
            select(User.id, User.first_name, User.last_name, User.timezone).where(
                User.id.in_(set(user_ids)), LIVE
            )
        )
    ).mappings()
    return {
        row["id"]: (
            joined_name(row["first_name"], row["last_name"]),
            str(row["timezone"] or "UTC"),
            row["first_name"] or None,
        )
        for row in rows
    }


async def _address_for(
    session: AsyncSession, user_id: UUID, channel: Channel, *, live_only: bool = True
) -> str | None:
    """Where to reach this person on this channel, or ``None``. Without
    ``live_only``, a soft-deleted account too until it is purged (`erased`).

    **WhatsApp always returns ``None`` today**, and that is the data rather than
    a stub: the three `phone_*` columns are deferred, so nobody has a number.
    Written as a real branch rather than an exception so the drain's `skipped`
    path is exercised by the only channel that can currently produce it.
    """
    if channel is not Channel.EMAIL:
        return None
    return (
        await session.execute(
            select(User.email).where(User.id == user_id, LIVE if live_only else not_(erased(User)))
        )
    ).scalar_one_or_none()


async def deliver(
    factory: async_sessionmaker[AsyncSession],
    *,
    notifier: Any | None,
    web_push: WebPushPort | None,
    settings: Settings,
    ids: Sequence[UUID],
    audiences: AudiencesPort | None = None,
) -> None:
    """Send these rows now, in a session of their own, after the request that
    queued them has committed and responded: the emails through `notifier`,
    the pushes through `web_push`, the contact tags through `audiences`, each
    only when there is one.

    **Only these rows**: anything else pending is the sweep's. A row whose
    request rolled back never existed, so there is nothing to send. A failure is
    logged and left pending; the hourly sweep retries it, as it always has.
    """
    if not ids:
        return
    try:
        async with factory() as session:
            now = dt.datetime.now(dt.UTC)
            if notifier is not None:
                await drain(session, notifier=notifier, now=now, settings=settings, ids=ids)
            if web_push is not None:
                await drain_push(session, web_push=web_push, now=now, ids=ids)
            if audiences is not None:
                await drain_emailit_tags(session, audiences=audiences, now=now, ids=ids)
            await session.commit()
    except Exception:
        logger.exception("could not send %d queued message(s) now; the sweep will retry", len(ids))
