"""What the platform tells people, and which of them hears it.

**One rule generates almost the whole table** (ADR 0025):

> A message caused by somebody goes to the party who did **not** cause it. A
> message caused by time going past goes to **both**.

Legacy told both parties everything, which tells each of them something they
already know: after an auto-confirming booking the mentee is looking at a
confirmation screen, and after an acceptance the mentor has just clicked the
button. The rule is written down because a vocabulary somebody maintains by hand
drifts, and because the exception below is only visibly principled beside it.

**The two confirmations are the same rule applied twice, not two rules**, with
one exception (owner, 2026-10-18): an auto-confirming booking tells **both**,
so the mentee has the confirmation and its session link in their inbox, not
only on screen. An acceptance tells the *mentee*.
They also differ in content — the mentee's carries the join link, the mentor's
says a booking arrived — which is why they are separate members rather than one
with a flag.

**Only messages with a producer are here.** Reviews, credits and vision boards
have none, so a member for them would be a template id nobody could send and a
vocabulary asserting a feature that does not exist (#21). Reminders are the one
exception and are named, because their schedule is settled and their absence is
the thing most likely to be mistaken for an oversight.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from app.domain.sessions import other_party

__all__ = [
    "AUDIENCE",
    "CREDIT_REMINDERS",
    "REMINDER_OFFSETS",
    "REMINDER_QUIET_AFTER_BOOKING",
    "REVIEW_REMINDER_AFTER",
    "REVIEW_REMINDER_INTERVAL",
    "REVIEW_REMINDER_KIND",
    "SESSION_REMINDERS",
    "SESSION_REMINDER_KINDS",
    "TEAM_NOTE",
    "Audience",
    "Channel",
    "CreditReminder",
    "Notification",
    "SessionReminder",
    "credit_reminder_kind",
    "recipients",
    "reminders_for",
    "session_reminders_for",
    "team_note_variables",
]


class Notification(StrEnum):
    """One thing the platform says. The key of the template map."""

    #: Booked on an offering that confirms itself. The mentee is looking at a
    #: confirmation screen; the mentor is the one learning something.
    SESSION_BOOKED = "session_booked"

    #: Booked on an offering that waits. Carries the deadline, because the
    #: mentor's slot is held until it passes.
    SESSION_REQUESTED = "session_requested"

    #: The mentor said yes. The mentee has been waiting on exactly this.
    REQUEST_ACCEPTED = "request_accepted"

    #: The mentor said no.
    REQUEST_DECLINED = "request_declined"

    #: The mentee took the request back before it was answered.
    REQUEST_WITHDRAWN = "request_withdrawn"

    #: A session both parties had agreed to is off. Either of them may do this,
    #: which makes it the only member whose audience is not knowable from the
    #: member alone.
    SESSION_CANCELLED = "session_cancelled"

    #: Nobody answered in time. **Both are told**, because nobody acted.
    REQUEST_EXPIRED = "request_expired"

    #: The application was approved. Not a session, so the audience table below
    #: does not reach it — see `recipients`. Carries the team's optional note
    #: as `team_note` (`teamNote`, decision 350), absent when none was left.
    MENTOR_APPROVED = "mentor_approved"

    #: A mentor's connected calendar stopped working — revoked in Google's own
    #: settings, or a token that aged out unused. **Not a session either**, so
    #: `AUDIENCE` does not reach it: there is one recipient and no other party
    #: to choose between.
    #:
    #: Sent once, when the connection moves to `error`. The sweep that finds
    #: these runs hourly and would otherwise say the same thing every hour —
    #: `record_failure` only matches an `active` row, so the second attempt
    #: writes nothing and tells nobody.
    CALENDAR_DISCONNECTED = "calendar_disconnected"

    #: A confirmed session is coming up. **Both parties**, because either can
    #: forget, and the legacy application sends this — not having it would be a
    #: regression against the app being replaced rather than a missing extra.
    SESSION_REMINDER = "session_reminder"

    #: The same, close enough that there is no time to rearrange. A separate
    #: member rather than the one above with a different interval, because the
    #: templates differ: this one is about turning up, that one about preparing.
    SESSION_LAST_REMINDER = "session_last_reminder"

    #: **The mentee is asked how the session went.** Fired by the transition into
    #: `completed`, not by a clock: `settle_attendance` decides `completed`
    #: against `no_show` from attendance, so a session nobody turned up to is
    #: structurally incapable of asking for a review. A timer set to "end plus
    #: ten minutes" would race that sweep and sometimes win.
    #:
    #: `Audience.MENTEE`, and that is the whole reason the message this replaces
    #: was withdrawn: it conflated a *platform* survey to both parties with a
    #: *mentor review* from the mentee, and shipping it would have asked a mentor
    #: to review the session they gave.
    #:
    #: **The platform survey is still not built.** It may come back; it is not
    #: this, and #21 says a vocabulary does not carry a member for a feature
    #: nobody is building.
    REVIEW_REQUESTED = "review_requested"

    #: **The mentor is told a review landed.** The first review message that is
    #: not addressed to the mentee, and a different thing from the request:
    #: decision 11's reasoning against telling the mentor was about the *ask* —
    #: "telling the subject it has been requested" — where this is about the
    #: result, which is a change to their own public record.
    #:
    #: **Written once, on the write, and not again on an edit.** The author has
    #: ten minutes to correct a typo, so the message links rather than quoting:
    #: an email carrying the text would be stale the moment it was fixed, and
    #: `sessionUrl` already settles that shape — the link is where the content
    #: lives.
    #:
    #: The loader does not reach this. Migrated reviews are written in SQL by
    #: `ReviewLoader`, not through `write_review`, so cutover does not send 53
    #: mentors an email about a review from 2025.
    REVIEW_RECEIVED = "review_received"

    #: **There is deliberately no separate reminder member.** The nudge a day
    #: later is the *same message asked again*, carrying `interval` so the
    #: template can say so — one template words both (`App: Review requested`) and a
    #: second member would need a second one nobody wrote.
    #:
    #: #21 governs: a vocabulary does not carry a member for a message nobody has
    #: written, and `template_for()` raises rather than falling back — so an
    #: unmapped member is a send that fails at the drain rather than a message
    #: that goes out sounding like a first ask.

    #: **The first credits landed**: finishing onboarding topped the month up to
    #: the mentee's credit level (decision 308), with `credit_count`, what that
    #: paid (decision 323).
    #:
    #: **Fired on profile completion, not on signup**, and that is the whole
    #: point rather than a scheduling detail: the credit is *granted* on
    #: completion, so a message sent at signup would tell somebody they have a
    #: credit before the lot exists. Signing up is free and finishing a profile
    #: is work — the message has to arrive where the work did.
    #:
    #: **Also when a save completes an onboarded mentee's four answers**
    #: (decision 358): migrated mentees who finished onboarding with none are
    #: paid the starter credit then, with the same notice.
    #:
    #: Only on the call that actually paid. A retried completion pays nothing,
    #: so it says nothing: an empty `top_up_levels` result is what the producer
    #: branches on.
    #:
    #: Not in `AUDIENCE` — like the mentor decisions below, this is about a
    #: *user* rather than a party to a session, so the producer names its
    #: recipient rather than deriving one.
    CREDITS_GRANTED = "credits_granted"

    #: **The month turned and the level was paid again** (decision 308). Enqueued
    #: by `grant_monthly_credits` for the users it actually paid, with
    #: `credit_count` — what they received, 1 to 3 — so a run that paid nothing
    #: tells nobody, and a second run in one month, which owes nothing, sends
    #: nothing.
    #:
    #: Not in `AUDIENCE`: about a *user* rather than a party to a session.
    CREDITS_RENEWED = "credits_renewed"

    #: **Credits about to expire, unused.** The one message here that is not
    #: about something that already happened — it exists to change what somebody
    #: does before the month ends.
    #:
    #: Sent only to people who hold credits that are actually expiring: a lot
    #: with no end date has nothing running out, and telling them otherwise is
    #: the false urgency people mute a sender over.
    #:
    #: **Its `kind` carries the period**, unlike every other reminder here. The
    #: rest fire once for one session and their dedup key needs no date; this
    #: one recurs every month for the same user, so a bare `c14` would deliver
    #: it once in their lifetime — see `CREDIT_REMINDERS`.
    CREDITS_EXPIRING = "credits_expiring"

    #: Somebody applied to be a mentor. **To the admins, not to a party of a
    #: session**, so `AUDIENCE` does not reach it — the recipients are a *set*
    #: resolved from live grants rather than one person named on a row, which is
    #: the first message here with that shape.
    #:
    #: Without it an application is found by somebody thinking to look, which is
    #: how a queue grows quietly.
    MENTOR_APPLICATION_RECEIVED = "mentor_application_received"

    #: **A mentee's thank-you clip is ready to review** (decision 372). To the
    #: admins `THANK_YOU_REVIEW_EMAILS` names, not to every admin: marketing
    #: reviews the clips. Queued with the clip, once, so a redelivered webhook
    #: sends nothing more. About an invite, so not in `AUDIENCE`.
    THANK_YOU_VIDEO_RECEIVED = "thank_you_video_received"

    #: **Somebody sent a form on the public site** (PRD 36): to the team's
    #: partnerships, nominations or support inbox, not to a person, and carrying the answers.
    SITE_REQUEST_RECEIVED = "site_request_received"

    #: And declined, carrying whatever note the reviewer gave: as `reason`
    #: (`declineReason`, empty when none) and as `team_note` (decision 350).
    MENTOR_DECLINED = "mentor_declined"

    #: **An admin paused an approved mentor** (Admin PRD, 2026-10-26): hidden on
    #: Explore, booked sessions kept. Only when it is news: not when a mentor
    #: pauses themselves, nor when an admin's pause already stands. No
    #: variables beyond the name, and **never the reason**, which is for admins
    #: only, so its `teamNote` is empty. Resuming sends nothing (Q8).
    MENTOR_PAUSED_BY_ADMIN = "mentor_paused_by_admin"

    #: Up to two nudges per pending request, 24 and 12 hours before `respond_by`
    #: where the lead allows each (`reminders_for`), as QStash callbacks; the
    #: on-booking message is `SESSION_REQUESTED`.
    MENTOR_RESPONSE_REMINDER = "mentor_response_reminder"

    #: **A self-paused mentor is nudged to come back.** One template, two
    #: cadences, at 08:00 in their own zone while they are still paused by
    #: themselves. With a return date: a week before, three days before and on
    #: the day, carrying `daysUntilReturn` (7, 3, 0) and `returnOn`. With no date
    #: ("Not sure yet"): 30 and 59 days after the pause began, carrying
    #: `daysPaused` (30, 59) with the other two empty. Nudges, never a switch:
    #: nobody is relisted by them and an undated pause has no cap (Calendar
    #: request, 2026-10-01; cadences and the single template by the owner, same
    #: day). Not in `AUDIENCE`: about a mentor's own listing, not a party to a
    #: session. The cadences are `domain.listing.RETURN_REMINDER_OFFSETS` and
    #: `UNDATED_REMINDER_DAYS`.
    MENTOR_RETURN_REMINDER = "mentor_return_reminder"

    #: **The mentor declined or cancelled, and suggested another time** (#339,
    #: decision 230). One message for both facts, in place of the decline or
    #: cancellation email — the mentee learns the session is off and what is
    #: offered instead together, not seconds apart. Carries `suggestedAfter`
    #: (`declined` or `cancelled`), the suggested time and when its hold lapses.
    SESSION_TIME_SUGGESTED = "session_time_suggested"

    #: **The suggested time is still held, and not for long.** Thirty minutes
    #: before the two-hour hold lapses, only while it is still unbooked.
    SESSION_SUGGESTION_REMINDER = "session_suggestion_reminder"

    #: **The mentee nudged the mentor about their pending request** (decision
    #: 294), once per session, carrying what they wrote as `reminder_message`.
    #: Not `MENTOR_RESPONSE_REMINDER`, which the platform schedules by itself;
    #: this one a person sent, so it carries their words. Checked at the drain:
    #: an answered or lapsed request is not nudged.
    MENTEE_REQUEST_REMINDER = "mentee_request_reminder"

    #: **Messages the recipient has not read** (Messages PRD, decision 303):
    #: one or two, 15 minutes after the send, at most one an hour, and only
    #: while their "Email me about unread messages" switch is on. A card per
    #: message, cut to 140 characters. Not in `AUDIENCE`: about a chat, and
    #: the recipient is the person the messages were sent to.
    MESSAGE_UNREAD_FEW = "message_unread_few"

    #: The same, for three or more: senders and counts, never the text.
    MESSAGE_UNREAD_MANY = "message_unread_many"

    #: **A message sent around a session between the two** (decision 303):
    #: from 15 minutes before it starts to 15 minutes after, emailed at once in
    #: full with the session. Always on, never held by the hour, and never
    #: emailed again as unread.
    MESSAGE_IN_SESSION_WINDOW = "message_in_session_window"

    #: **Every approved mentor is invited to the Platform wrap** (decision 379;
    #: letter mentors too, owner 2026-12-20). Queued once per mentor and
    #: edition by `scripts/wrap_edition.py invite`, carrying the link's path
    #: and three platform figures; dropped at send time once the edition stops
    #: inviting (`domain.wraps.check_entry_email`), the mentor is no longer
    #: approved, or they unsubscribed from marketing (decision 381).
    WRAP_PLATFORM_INVITE = "wrap_platform_invite"

    #: **The Platform wrap reminder** (owner, 2026-12-20): every approved mentor
    #: not unsubscribed, whether or not an invitation went (the invitation's
    #: rules, not its sent rows), sent once by `invite --reminder`.
    WRAP_PLATFORM_REMINDER = "wrap_platform_reminder"

    #: **A letter mentor is told their letter is ready** (decision 379). Queued
    #: once per mentor and edition by the same `invite` command on a letter
    #: edition, carrying the members-only letter's path; dropped at send time
    #: once the edition stops sending, the mentor's letter no longer shows, or
    #: they unsubscribed from marketing (decision 381).
    WRAP_LETTER_READY = "wrap_letter_ready"


class Audience(StrEnum):
    """Who hears a session message.

    Four values rather than two ids, because three of them are knowable from the
    message alone and one is not — and collapsing that difference would mean
    every call site passing an actor it usually does not need.
    """

    MENTOR = "mentor"
    MENTEE = "mentee"
    #: Whichever party did not act. `SESSION_CANCELLED` alone, because it is the
    #: only action either party may take.
    OTHER_PARTY = "other_party"
    #: Nobody acted, so nobody already knows.
    BOTH = "both"


#: The rule, as a table. Absent means the message is not about a session.
AUDIENCE: dict[Notification, Audience] = {
    #: **Both, the one exception to "who did not act"** (owner, 2026-10-18):
    #: the mentee is looking at the confirmation, but wants it in their inbox
    #: too, with the session link, rather than nothing until the first reminder.
    Notification.SESSION_BOOKED: Audience.BOTH,
    Notification.SESSION_REQUESTED: Audience.MENTOR,
    Notification.REQUEST_ACCEPTED: Audience.MENTEE,
    Notification.REQUEST_DECLINED: Audience.MENTEE,
    Notification.REQUEST_WITHDRAWN: Audience.MENTOR,
    Notification.SESSION_CANCELLED: Audience.OTHER_PARTY,
    Notification.REQUEST_EXPIRED: Audience.BOTH,
    Notification.MENTOR_RESPONSE_REMINDER: Audience.MENTOR,
    Notification.SESSION_REMINDER: Audience.BOTH,
    #: **Both to the mentee, and neither to the mentor.** A review is one
    #: party's account of the other's work; telling the subject it has been
    #: requested is a different message that nobody has asked for.
    Notification.REVIEW_REQUESTED: Audience.MENTEE,
    #: **The one review message that is not the mentee's.** A review is one
    #: party's account of the other's work; the subject is told it exists
    #: because it is now on their profile, which is a fact about them.
    Notification.REVIEW_RECEIVED: Audience.MENTOR,
    Notification.SESSION_LAST_REMINDER: Audience.BOTH,
    #: Both about an offer made *to* the mentee; the mentor made it.
    Notification.SESSION_TIME_SUGGESTED: Audience.MENTEE,
    Notification.SESSION_SUGGESTION_REMINDER: Audience.MENTEE,
    #: The mentee sent it; the mentor is the one who has not answered.
    Notification.MENTEE_REQUEST_REMINDER: Audience.MENTOR,
}


def recipients(
    notification: Notification,
    *,
    mentor_id: UUID,
    mentee_id: UUID,
    actor_id: UUID | None = None,
) -> tuple[UUID, ...]:
    """Who to tell, in a stable order.

    ``actor_id`` is needed only by :attr:`Audience.OTHER_PARTY` and is ``None``
    for everything else — including every message a sweep produces, where the
    honest answer is that nobody acted.

    **A cancellation with no actor tells both.** That is unreachable through the
    API, where cancelling requires a caller, and it is the right answer if
    anything ever reaches it: telling both is a message somebody did not need,
    where telling neither is a session called off in silence.

    Raises :class:`KeyError` for a message that is not about a session, which is
    deliberate — `MENTOR_APPROVED` has no mentor and mentee to choose between,
    and returning an empty tuple would let a caller send it to nobody and not
    notice.
    """
    audience = AUDIENCE[notification]
    if audience is Audience.MENTOR:
        return (mentor_id,)
    if audience is Audience.MENTEE:
        return (mentee_id,)
    if audience is Audience.BOTH:
        return (mentor_id, mentee_id)
    if actor_id in (mentor_id, mentee_id):
        return (other_party(mentor_id=mentor_id, mentee_id=mentee_id, actor_id=actor_id)[0],)
    return (mentor_id, mentee_id)


class Channel(StrEnum):
    """How it is delivered.

    **Email reaches everybody today; WhatsApp reaches nobody**, because the three
    ``phone_*`` columns are deferred and the migration runbook lists phone
    collection as post-cutover work. So a message declared for both channels is
    delivered on one for now, and that is a fact about the data rather than
    about the code.

    ADR 0006 bounds the WhatsApp side: platform-to-user transactional only.
    Mentor-to-mentee conversation stays in-platform, because handing both sides
    of a paid booking a direct off-platform channel is disintermediation by
    default rather than by decision.
    """

    EMAIL = "email"
    WHATSAPP = "whatsapp"
    #: Web Push to the recipient's subscribed browsers (decision 312). Queued
    #: beside the email of an event in `domain.push.SESSION_PUSHES`.
    PUSH = "push"
    #: A product analytics event (PRD 30), not a message to anybody: an
    #: `outbox_events.destination` only, sent by `drain_analytics`.
    ANALYTICS = "analytics"
    #: A member's Emailit contact to bring up to date (decision 377), not a
    #: message: an `outbox_events.destination` only, sent by `drain_member_sync`.
    EMAILIT_MEMBER = "emailit_member"
    #: A tag to add to a person's Emailit contact (decision 372), not a
    #: message: an `outbox_events.destination` only, sent by `drain_emailit_tags`.
    EMAILIT_TAG = "emailit_tag"
    #: A confirmed session's room, invite and reminders to make (decision 401),
    #: not a message: an `outbox_events.destination` only, sent by `drain_setups`.
    SESSION_SETUP = "session_setup"


def unique(ids: Iterable[UUID]) -> tuple[UUID, ...]:
    """Order-preserving de-duplication, for a caller assembling an audience.

    Not used by :func:`recipients`, whose outputs cannot repeat — ``mentor_id``
    and ``mentee_id`` differ by the ``no_self_booking`` check. It exists for the
    caller that unions two audiences, where the same person can legitimately
    appear twice.
    """
    seen: dict[UUID, None] = {}
    for value in ids:
        seen.setdefault(value, None)
    return tuple(seen)


#: Where an admin decision's note to the person it is about rides its outbox
#: row (decision 350); templates show it as `teamNote`. One key for every
#: decision, so a later one needs no new variable or template section.
TEAM_NOTE = "team_note"


def team_note_variables(note: str | None) -> dict[str, str]:
    """An admin decision's note as outbox variables: absent with none, so a
    decision without one queues exactly what it did before."""
    return {TEAM_NOTE: note} if note else {}


#: How long before the deadline each reminder fires, keyed by a name that goes
#: on the wire and into the outbox row.
#:
#: **Measured back from `respond_by`, not forward from the booking**, and that is
#: the only well-formed reading: the gap from booking to deadline can be as short
#: as the notice floor less the response window (decision 278), so a reminder
#: twenty-four hours *after* booking would fire after the deadline had already
#: passed on every minimum-notice request.
#:
#: `on_booking` is absent because it is not scheduled — it is enqueued directly
#: by the booking that causes it, which needs no scheduler and cannot be missed.
REMINDER_OFFSETS: dict[str, dt.timedelta] = {
    "t24": dt.timedelta(hours=24),
    "t12": dt.timedelta(hours=12),
}

#: How soon after a booking a deadline reminder is still worth sending: one due
#: earlier repeats the request the mentor was just sent (`reminders_for`).
REMINDER_QUIET_AFTER_BOOKING = dt.timedelta(hours=1)


@dataclass(frozen=True, slots=True)
class SessionReminder:
    """One nudge before a session: when it fires, and what it says it is."""

    #: What the callback carries, and what the outbox dedups on. Prefixed `s`
    #: so a session reminder can never be mistaken for a response reminder —
    #: the two mean different things and require different statuses.
    kind: str
    notification: Notification
    before: dt.timedelta
    #: The words the template renders for `intervaltime`. Here rather than in a
    #: resolver because it is a property of the schedule: change the offset and
    #: the wording has to move with it, and separating them is how a message
    #: ends up saying "24 hours" an hour before.
    interval: str


@dataclass(frozen=True, slots=True)
class CreditReminder:
    """One nudge before credits expire: how far out, and what it says it is."""

    #: The dedup key's stable half. Prefixed `c` for the reason `s` and `t` and
    #: `r` exist — four kinds of reminder now share one column, and a bare `14`
    #: would let one rule fire another's.
    kind: str
    before: dt.timedelta
    #: The words the template renders. Beside the offset rather than derived at
    #: send time, so changing one moves the other — the note `SessionReminder`
    #: already carries, and the reason a message cannot end up saying "two
    #: weeks" seven days out.
    interval: str


#: When somebody sitting on unused credits is nudged. **Two weeks, then one.**
#:
#: The first is far enough out to book something; the second is the last
#: realistic chance, since the booking floor is 24 hours and a mentor may not
#: answer immediately. Both are relative to the expiry itself rather than to the
#: month, so a lot with an unusual expiry is nudged correctly without this
#: knowing anything about the calendar.
CREDIT_REMINDERS: tuple[CreditReminder, ...] = (
    CreditReminder("c14", dt.timedelta(days=14), "two weeks"),
    CreditReminder("c7", dt.timedelta(days=7), "one week"),
)


def credit_reminder_kind(reminder: CreditReminder, expires_at: dt.datetime) -> str:
    """The dedup key for one nudge about one expiry.

    **The period is in the key, and this is the only reminder that needs it.**
    Every other one fires once for one session, so `uq_outbox_events_reminder`
    on `(entity_id, event_type, kind, recipient, destination)` is already unique per event.
    This message recurs monthly for the same user, and `entity_id` is that user
    — so a bare `c14` would be unique across their whole lifetime and they would
    be nudged exactly once, ever.

    Rendered to the month rather than the day: every lot granted in one month
    shares one expiry, which is the same fact
    `uq_credit_lots_one_monthly_grant_per_period` keys on.
    """
    return f"{reminder.kind}:{expires_at:%Y-%m}"


#: When a confirmed session is nudged: **24 hours, 1 hour, 30 minutes and 5
#: minutes before**, the legacy app's cadence (owner, 2026-10-09, #385).
#:
#: The first three are `Session Reminder`, whose sentence reads "your session
#: ... is happening {intervaltime}", so the words complete it: "Tomorrow", "in 1
#: Hour", "in 30 Minutes", as the legacy app sent them (`MenteeSessionPush`,
#: `MentorSessionPush`). Five minutes before is `Session Last Reminder`, the
#: legacy `LoopSessionLastReminder`, about turning up now; its template has no
#: `intervaltime`, so its words are never rendered.
#:
#: The booking floor is 24 hours, so a session booked at the minimum notice has
#: its 24-hour reminder already behind it — dropped rather than fired, for the
#: reason :func:`reminders_for` gives.
SESSION_REMINDERS: tuple[SessionReminder, ...] = (
    SessionReminder("s24", Notification.SESSION_REMINDER, dt.timedelta(hours=24), "Tomorrow"),
    SessionReminder("s1", Notification.SESSION_REMINDER, dt.timedelta(hours=1), "in 1 Hour"),
    SessionReminder(
        "s30", Notification.SESSION_REMINDER, dt.timedelta(minutes=30), "in 30 Minutes"
    ),
    SessionReminder(
        "s5", Notification.SESSION_LAST_REMINDER, dt.timedelta(minutes=5), "in 5 Minutes"
    ),
)

#: The kinds a callback may carry, and what each one is about. Looked up rather
#: than parsed, so a kind nobody defined is refused at the door instead of
#: reaching a handler that has to guess.
SESSION_REMINDER_KINDS = {reminder.kind: reminder for reminder in SESSION_REMINDERS}

#: The reminder the Meet link arrives with (#384): the last one every party
#: gets before the session, so the link spends as little time as possible on
#: their calendars, where it is a way in that skips the session page. Derived,
#: so a change to the cadence moves it.
LAST_REMINDER_KIND = min(SESSION_REMINDERS, key=lambda reminder: reminder.before).kind

#: How long after the request the mentee is nudged once.
#:
#: **A day, and only one.** Long enough that the session is behind them and
#: short enough that they remember it; a second nudge for an unpaid, optional
#: favour is the shape people mute a sender over.
REVIEW_REMINDER_AFTER = dt.timedelta(hours=24)

#: What marks a review request as the repeat rather than the first ask.
#:
#: **It is also the dedup key.** `uq_outbox_events_reminder` is partial on
#: `payload ? 'kind'`, so the first ask — which carries no kind — sits outside
#: the index and is free to exist alongside the nudge, while a second sweep's
#: nudge conflicts with the first and does nothing. Two rows, one message type,
#: and the index tells them apart.
#:
#: Prefixed `r` for the reason `s` exists: `t24` is a response reminder and `s24`
#: a session reminder, and a bare `24` would let one rule fire another's.
REVIEW_REMINDER_KIND = "r24"

#: What the reminder's template renders to say the ask is a repeat.
#:
#: Carried the way `SessionReminder.interval` is: the words travel with the
#: schedule rather than being derived at send time, so changing the offset moves
#: the wording with it. Its **absence** is what marks the first ask — the
#: template branches on that.
REVIEW_REMINDER_INTERVAL = "a day"


def session_reminders_for(
    starts_at: dt.datetime, *, now: dt.datetime
) -> tuple[tuple[SessionReminder, dt.datetime], ...]:
    """Which session reminders are still ahead, and when each fires.

    Same rule as :func:`reminders_for`: one whose moment has passed is dropped
    rather than fired immediately. At the 24-hour booking floor that is the
    24-hour reminder, and sending it on confirmation would be the confirmation
    message again, saying the session is tomorrow when the mentee just booked it
    for tomorrow.
    """
    return tuple(
        (reminder, starts_at - reminder.before)
        for reminder in SESSION_REMINDERS
        if starts_at - reminder.before > now
    )


def reminders_for(
    respond_by: dt.datetime, *, now: dt.datetime
) -> tuple[tuple[str, dt.datetime], ...]:
    """Which reminders to schedule for a request booked at ``now``, and when.

    **A reminder due within `REMINDER_QUIET_AFTER_BOOKING` of the booking is
    dropped**, not only one already past: the mentor has just been sent the
    request itself, and a "please respond" a few minutes later says the same
    thing again. Which reminders that removes depends on the configured window
    (decision 278), so it is one rule rather than a per-window list: with a
    12-hour window, a booking at the 24-hour floor would otherwise get `t12`
    at the moment it was made.

    Returns pairs rather than a mapping so the order is the order they fire in,
    which is what a reader checking a schedule wants to see.
    """
    return tuple(
        (kind, respond_by - offset)
        for kind, offset in REMINDER_OFFSETS.items()
        if respond_by - offset > now + REMINDER_QUIET_AFTER_BOOKING
    )
