"""Sessions, their lifecycle history, and the writes that move them along.

**Booking and the four transitions have landed**, and so has the refund rule
(decision 229, `domain/refunds.py`), which reads who acted and when — never
`session_events.reason_code`, which is captured for reporting.

``starts_at`` goes out as a UTC instant and is never rendered into a local
string. The browser knows the viewer's zone; the server does not, and a session
between Lagos and Toronto has no single correct local time. That is the same
rule the availability schemas follow, and for the same reason.

**Both parties see the message bodies.** ``booking_message`` is what the mentee
wrote to the mentor and ``reason_text`` is why a session ended — each is
addressed to the other party by construction. An admin sees them too: they
already read profiles and availability, and a grant is a grant.

That does **not** contradict the transform's rule that ``report()`` prints no
message body. A report is pasted into terminals and tickets with no access
control; this is an authenticated endpoint behind a scoped query. Treating them
as one problem would be applying a rule past its reason.
"""

from __future__ import annotations

import datetime as dt
from typing import Annotated, cast
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field

from app.api.schemas.common import Normalised, PersonBaseRead, SessionTypeRefRead
from app.domain.attendance import (
    DOOR_STATUSES,
    door_window,
    entry_trouble_applies,
    has_entry_trouble,
    join_window,
)
from app.domain.attribution import entry_point_or_none
from app.domain.enums import (
    ActorType,
    AttendanceStatus,
    EntryPoint,
    MeetingProvider,
    MissedReason,
    SessionParty,
    SessionReasonCode,
    SessionStatus,
)
from app.domain.intake import MAX_ANSWER_LENGTH, MAX_OPTIONS, MAX_QUESTIONS
from app.domain.meetings import meet_invite_for
from app.domain.missed_reasons import NOTE_MAX_LENGTH
from app.domain.refunds import RefundPolicy
from app.domain.request_reminders import REMINDER_MESSAGE_MAX_LENGTH
from app.domain.suggestions import SuggestionStatus


class PartyRead(PersonBaseRead):
    """One of the two people in a session, as the other one sees them.

    **Every name here is nullable, and that is the data rather than caution.**
    `users.first_name` and `last_name` are both nullable columns, and the M2
    transform maps them straight from optional Bubble fields — `record.get("First
    Name")` — so a migrated user who never filled one in has `NULL`. A party with
    no name at all is a real state, and the nulls go out as nulls: substituting
    "Unknown" here would be a display decision made in the wrong layer, in one
    language, that no client could change.

    `avatar_url` is null for two independent reasons — the column is nullable,
    and the whole `user_profiles` row may not exist. Both arrive as the same
    null, which is why the join is outer.

    **No email, no slug, no `last_active_at`.** The parties are meeting; that
    does not make the rest of each other's account their business.
    """

    timezone: str | None = Field(
        default=None,
        description=(
            "This party's IANA time zone, for showing the other side what the "
            "hour is for them. `null` when they deleted their account."
        ),
    )
    joined_at: dt.datetime | None = Field(
        default=None,
        description=(
            "When this party marked themselves present, or `null` if they have "
            "not. **The first arrival, not the latest** — pressing Join again "
            "after a dropped call does not move it.\n\n"
            "`null` while a session is upcoming is the ordinary case, not a "
            "signal.\n\n"
            "**This is the Join press, and it is what lets a party back in** "
            "after arrivals stop. For an EduFurther video session it is not "
            "attendance: that is `in_room_at` (#382)."
        ),
    )
    in_room_at: dt.datetime | None = Field(
        default=None,
        description=(
            "When the video provider first saw this party in the room, for an "
            "EduFurther video (Daily) session; `null` until it has, and always "
            "`null` for Google Meet and custom venues, which report no "
            "presence. **The earliest sighting**, so a dropped call and a "
            "rejoin do not move it.\n\n"
            "**It means *has been in the room*, not *is in the room now*.** "
            "Leaving does not clear it, so do not use it for a live *Here now*: "
            "that is `in_room`. Use it for *Joined* / *Didn't join*, and "
            "`joined_at` to decide who may re-enter. For a video session, "
            "attendance follows this: a party seen before arrivals stop is "
            "`attended`, and pressing Join without entering the room is not."
        ),
    )
    in_room: bool | None = Field(
        default=None,
        description=(
            "Whether this party is in the video room **now**, for an "
            "EduFurther video (Daily) session (#394): `true` from the moment "
            "Daily reports them joining until it reports them leaving, and "
            "`true` again on a rejoin. A party open in two tabs stays `true` "
            "until both have left.\n\n"
            "`false` once the session has ended, whatever Daily last said, "
            "because the room closes then and a lost leave must not keep "
            "somebody in it.\n\n"
            "**`null` means *not reported*, not *absent***: Google Meet and "
            "custom venues send no presence, and neither does a session with "
            "no video room. Show nothing live for `null`.\n\n"
            "Live within seconds of Daily's own webhook, so a page polling the "
            "session sees a change on its next read."
        ),
    )
    entry_trouble: bool | None = Field(
        default=None,
        description=(
            "Whether the video call is not opening for this party (decision "
            "392): they pressed Join or Rejoin twice, or once five minutes ago, "
            "and Daily has not seen them join since, and they are not in the "
            "room now. Clears as soon as Daily sees them join after that press.\n\n"
            "**Or the call page reported it** (decision 393, `call-report`): "
            "the call would not load or join, the browser is unsupported, or the "
            "camera or microphone is blocked for this site, which counts even "
            "while they are in the room. A later join clears a report, a blocked "
            "camera excepted.\n\n"
            "Offer `POST /sessions/{id}/move-to-meet` while either party has "
            "it.\n\n"
            "**`null` when it cannot apply**: a Google Meet or custom venue, a "
            "session with no video room, one already moved to Meet, one not "
            "`confirmed`, and outside arrivals (from `join_opens_at` to "
            "`join_closes_at`). A press made while already in the room does "
            "not count."
        ),
    )
    attendance_status: AttendanceStatus = Field(
        default=AttendanceStatus.PENDING,
        description=(
            "**`pending` means *we do not know yet*, not absent.** It is the "
            "state of every party until the join window shuts, and counting it "
            "as absence would report everybody with a session next week as "
            "unreliable.\n\n"
            "A party with no attendance record at all reports `pending` too — "
            "two of the migrated bookings have no participant row, and a "
            "missing row is not an arrival."
        ),
    )


class AnswerPreviewFirstRead(BaseModel):
    """The first answered question, as one line."""

    question_text: str = Field(
        description=(
            "The question as it was asked at booking; for answers from before that "
            "wording was kept, as it reads now."
        )
    )
    text: str = Field(
        description=(
            "The answer as plain text: the written answer, the chosen options "
            "joined with `, `, or a file's name. May be long; clamp it client-side."
        )
    )


class AnswerPreviewRead(BaseModel):
    """Enough of the intake answers to show on a row without a second request."""

    count: int = Field(
        ge=1,
        description=(
            "How many questions were **answered**: the entries of "
            "`GET /sessions/{id}/answers` with `answered: true`. That list also "
            "carries the questions left blank, which are not counted here."
        ),
    )
    first: AnswerPreviewFirstRead = Field(
        description=(
            "The first **answered** question in the form's order: the first entry of "
            "that list with `answered: true`, skipping any blank before it."
        )
    )


class SuggestionRead(BaseModel):
    """Another time the mentor offered when ending this session (#339)."""

    id: str
    starts_at: dt.datetime = Field(description="The offered time. UTC instant.")
    duration_minutes: int
    held_until: dt.datetime = Field(
        description="Until when the time is kept for the mentee alone — two hours from the offer."
    )
    status: SuggestionStatus = Field(
        description=(
            "`active` while held and unbooked; `booked` once the mentee booked "
            "it; `expired` once the hold lapsed unbooked. An expired time may "
            "still be free — re-read `/slots` — but is no longer held. **On a "
            "declined session the offer is approved in advance**, so even when "
            "`expired` its mentee may still book that time while it is free, "
            "and the booking confirms at once; `expired` only means it is no "
            "longer kept for them alone."
        )
    )
    booked_session_id: str | None = Field(
        default=None, description="The session it became, once `booked`."
    )


class JoinRead(BaseModel):
    """Your arrival, recorded, and where to go (#379 follow-up).

    Declared for the reason `DoorRead` is: an untyped dict published the
    response as an arbitrary object, and a generated client got neither field.
    """

    joined: bool = Field(description="Always `true`: a refused arrival is a `409`, never `false`.")
    meeting_url: str | None = Field(
        description=(
            "Where to go. For a Daily session it carries a token minted for you, "
            "expiring when the session ends, and is never stored; for any other "
            "venue it is the session's own address.\n\n"
            "**`null` on a success** means your arrival is recorded but the "
            "venue could not be reached or none is configured — different from "
            "being refused, and worth showing as such."
        )
    )


class DoorRead(BaseModel):
    """Your way into a running session's room (#379).

    **A declared schema rather than a dict**, which Codex caught: returning
    `dict[str, object]` published the response as an arbitrary object, so a
    client generated from the spec got no `meeting_url` property at all and had
    to cast — the opposite of what publishing the contract is for.

    Deliberately carries no `joined`: this endpoint records nothing, and a field
    a client could read an arrival into would undo the reason it exists apart
    from `/join`.
    """

    meeting_url: str | None = Field(
        description=(
            "Where to go. For a Daily session it carries a token minted for you, "
            "expiring when the session ends, and is never stored; for any other "
            "venue it is the session's own address.\n\n"
            "**`null` on a success** means the venue could not be reached or "
            "none is configured — different from being refused, and worth "
            "showing as such."
        )
    )


class SessionRead(BaseModel):
    """One session, as either party sees it."""

    id: str
    #: Both ids are returned so a client can tell which side of the session the
    #: viewer was on. `/users/{id}/sessions` returns every session that user is
    #: a party to, in one list, because a user may be a mentor and a mentee —
    #: dual roles are free by design.
    mentor_id: str
    mentee_id: str
    #: The same two people again, named. The bare ids stay because removing them
    #: would break every client reading them today, and because a client that
    #: only needs "which side was I on" should not have to reach into an object.
    mentor: PartyRead
    mentee: PartyRead
    session_type_id: str | None = Field(
        default=None,
        description=(
            "The mentor's offering this was booked against. Null only on rows "
            "predating the migration that gave every mentor a session type."
        ),
    )
    #: The same offering, named — the session's heading. `null` exactly when
    #: `session_type_id` is.
    session_type: SessionTypeRefRead | None = None
    status: SessionStatus = Field(
        description=(
            "The lifecycle state. **Not derived from attendance** — a session is "
            "`pending_mentor_approval` at creation and `cancelled` if called "
            "off, and neither has attendance to derive from."
        )
    )
    starts_at: dt.datetime = Field(
        description="UTC instant. Render in the viewer's zone client-side."
    )
    duration_minutes: int
    topic: str | None = None
    booking_message: str | None = Field(
        default=None,
        description="What the mentee wrote when booking. Visible to both parties.",
    )
    meeting_provider: MeetingProvider | None = None
    meeting_url: str | None = Field(
        default=None,
        description=(
            "Where the session happens. Generated per session — a static "
            "personal room means back-to-back sessions share it and an early "
            "joiner walks into the previous one."
        ),
    )
    meet_invite_email: str | None = Field(
        default=None,
        description=(
            "On a Google Meet session, the address **you**, the caller, were "
            "invited with: sign in to Google with this account and Meet lets you "
            "straight in; any other account waits to be admitted. A Gmail `+` "
            "alias is invited as the plain address (`ada+edu@gmail.com` → "
            "`ada@gmail.com`). Null on any other venue, and for a caller who is "
            "not a party. Never the other party's address."
        ),
        examples=["ada@gmail.com"],
    )
    respond_by: dt.datetime | None = Field(
        default=None,
        description=(
            "When this request stops waiting and becomes `expired`, shown to "
            "users as **Unconfirmed**: `response_window_hours` (on the mentor profile) "
            "before the session, fixed when the request was made.\n\n"
            "**Null on an offering that auto-confirms**, where nothing is "
            "awaiting an answer — not merely unset. A `confirmed` session never "
            "has one.\n\n"
            "Measured backwards from `starts_at`, so the guarantee is to the "
            "*mentee*: you learn the answer before the session, early enough "
            "for it to be useful. It stays on the row after the mentor answers, "
            "as a record of how long they actually had."
        ),
    )
    join_opens_at: dt.datetime | None = Field(
        default=None,
        description=(
            "When either party may first mark themselves present: ten minutes "
            "before the start unless the platform is configured otherwise, and "
            "never more than ten, because cancelling stays open until then.\n\n"
            "**Sent rather than left to the client to compute**, because the "
            "lead is a setting. A client hardcoding any number drifts from us "
            "the day it changes, and drifts silently."
        ),
    )
    join_closes_at: dt.datetime | None = Field(
        default=None,
        description=(
            "When the window shuts — fifteen minutes after the start, or the "
            "session's end if it is shorter than that. Joining after it is "
            "refused, and the session's outcome is decided from this "
            "instant.\n\n"
            "**This is the instant a waiting participant needs**, and the "
            'reason it is here: *"your mentor can still join until 15:15"* is '
            'correct, where *"wait up to fifteen minutes"* is wrong for '
            "somebody who arrived at 15:14."
        ),
    )
    door_closes_at: dt.datetime | None = Field(
        default=None,
        description=(
            "Until when `POST /sessions/{id}/door` hands you a way back into the "
            "room — the session's end. It opens at `join_opens_at`.\n\n"
            "**It ends with the session, because the room does.** Arriving "
            "stops fifteen minutes in, because that is when the outcome is "
            "decided; getting back in after a dropped call does not, because "
            "the session is still running. Show Rejoin until this instant.\n\n"
            "**Never earlier than `join_closes_at`.** For a session longer than "
            "fifteen minutes it is later — that stretch is what the door is "
            "for. For a shorter one the two are equal: arrivals stop when the "
            "session ends, as the room does.\n\n"
            "**`null` when the session has no door at all** — never agreed to, "
            "or called off. It is *not* null once the session settles as "
            "`completed` or `no_show`, so do not key Rejoin off `status`: the "
            "outcome is decided while the room is still open.\n\n"
            "Published so you never compute it. A client adding the duration to "
            "`starts_at` itself drifts from us the day the rule changes."
        ),
    )
    created_at: dt.datetime = Field(description="When the session was booked.")
    cancelled_by: SessionParty | None = Field(
        default=None,
        description=(
            "Which party called the session off: `mentor` or `mentee`, when "
            "they cancelled as themselves.\n\n"
            "**`null` on every status but `cancelled`**, and on a cancellation "
            "nobody in the session made: an admin, the system, or a migrated "
            "booking whose canceller is not recorded. Show those as plain "
            '"Cancelled".'
        ),
    )
    suggestion: SuggestionRead | None = Field(
        default=None,
        description=(
            "Another time the mentor offered when they declined or cancelled "
            "this session. `null` when none was."
        ),
    )
    answers_preview: AnswerPreviewRead | None = Field(
        default=None,
        description=(
            "What the mentee answered on the offering's form, in brief: how many "
            "answers and the first. `null` when there are none, including every "
            "migrated booking. The full list, files included, is "
            "`GET /sessions/{id}/answers`, read by the same people as this session."
        ),
    )
    mentee_attendance_rate: int | None = Field(
        default=None,
        description=(
            "How often this mentee has turned up, as a whole-number percentage "
            "of the sessions they booked that have finished.\n\n"
            "**`null` means no data, and a client must render it as *New "
            "mentee* rather than as `0%`.** Zero says *never shows up*; null "
            "says *we do not know yet*, and every mentee's first booking is "
            "null. The API does not send the words: substituting them here "
            "would be a display decision made in the wrong layer, in one "
            "language, that no client could change — the same reason a party "
            "with no name comes back with nulls rather than *Unknown*.\n\n"
            "Counted over **finished** sessions only. A cancelled one is not a "
            "missed one, and a confirmed one next week has not happened; "
            "either in the denominator would report an absence that never "
            "occurred.\n\n"
            "**There is no matching mentor rate here.** The mentor's is on "
            "their public profile, and it counts sessions they *hosted* — a "
            "different population from the same person's mentee record, which "
            "is why the two are never pooled."
        ),
    )
    mentee_attendance_sessions: int = Field(
        default=0,
        description=(
            "How many sessions `mentee_attendance_rate` is measured over: the "
            '"(12 sessions)" beside "90%". The rate\'s own denominator, so '
            "finished sessions where the mentee was expected, no-shows included. "
            "`0` with a `null` rate is a new mentee."
        ),
    )
    missed_reason_sent: bool = Field(
        default=False,
        description=(
            "Whether **you**, the caller, have said why you missed this session "
            "(`POST /sessions/{id}/missed-reason`). Always about the viewer: it "
            "says nothing about the other party, who never sees your reason, and "
            "an admin listing somebody's sessions reads their own flag, not "
            "that user's."
        ),
    )
    reminder_sent_at: dt.datetime | None = Field(
        default=None,
        description=(
            "When the mentee reminded the mentor about this request "
            "(`POST /sessions/{id}/reminder`), or `null` if they have not. At "
            "most once per session, and visible to both parties."
        ),
    )
    moved_to_meet_at: dt.datetime | None = Field(
        default=None,
        description=(
            "When this EduFurther video session was moved to Google Meet because "
            "the call would not open for one party (decision 392), or `null`. "
            "From then `meeting_provider` is `google_meet` and every way in "
            "(`/join`, `/door`) hands over the Meet, for both parties."
        ),
    )
    refund_until: dt.datetime | None = Field(
        default=None,
        description=(
            "Until when **the mentee** cancelling gets the credit back: `starts_at` "
            "minus the deployment's refund window (`MENTEE_CANCEL_REFUND_HOURS`, "
            "twelve unless configured). Cancelling at exactly this instant still "
            "refunds. Read it rather than repeating the number, so changed "
            "configuration cannot leave the copy stating an old window.\n\n"
            "Set on a **confirmed** session only, `null` otherwise. A pending "
            "request withdrawn or declined always refunds, and a finished or "
            "called-off session has nothing left to refund. It is about the "
            "mentee's cancellation: a mentor cancelling always refunds the mentee."
        ),
    )

    @classmethod
    def from_row(
        cls,
        row: dict[str, object],
        *,
        opens_before: dt.timedelta,
        closes_after: dt.timedelta,
        refunds: RefundPolicy,
        now: dt.datetime | None = None,
    ) -> SessionRead:
        # Derived here rather than stored, because it is `starts_at` plus two
        # constants and a stored copy would be a second definition to drift.
        starts_at = cast(dt.datetime, row["starts_at"])
        length = int(str(row["duration_minutes"]))
        opens, closes = join_window(starts_at, length, opens_before=opens_before)
        _, door_closes = door_window(
            starts_at, length, opens_before=opens_before, closes_after=closes_after
        )
        # Null rather than a time when there is no door, reusing the one set that
        # says which sessions have one — so this field and the endpoint cannot
        # disagree about whether a cancelled session can be entered.
        has_door = SessionStatus(str(row["status"])) in DOOR_STATUSES
        confirmed = SessionStatus(str(row["status"])) is SessionStatus.CONFIRMED
        at = now or dt.datetime.now(dt.UTC)
        # Entry trouble, and the move it offers, by the move's own rule.
        trouble_applies = entry_trouble_applies(
            status=row["status"],
            provider=_text(row["meeting_provider"]),
            has_room=bool(row.get("external_room_id")),
            starts_at=starts_at,
            duration_minutes=length,
            now=at,
            opens_before=opens_before,
        )
        return cls(
            id=str(row["id"]),
            mentor_id=str(row["mentor_id"]),
            mentee_id=str(row["mentee_id"]),
            mentor=party_of(row, "mentor", trouble_applies=trouble_applies, now=at),
            mentee=party_of(row, "mentee", trouble_applies=trouble_applies, now=at),
            session_type_id=str(row["session_type_id"]) if row["session_type_id"] else None,
            session_type=SessionTypeRefRead.of(
                row["session_type_id"], row.get("session_type_name")
            ),
            status=SessionStatus(str(row["status"])),
            starts_at=row["starts_at"],  # type: ignore[arg-type]
            duration_minutes=int(str(row["duration_minutes"])),
            topic=str(row["topic"]) if row["topic"] else None,
            booking_message=str(row["booking_message"]) if row["booking_message"] else None,
            meeting_provider=(
                MeetingProvider(str(row["meeting_provider"])) if row["meeting_provider"] else None
            ),
            meeting_url=str(row["meeting_url"]) if row["meeting_url"] else None,
            meet_invite_email=_meet_invite_email(row),
            respond_by=row.get("respond_by"),  # type: ignore[arg-type]
            join_opens_at=opens,
            join_closes_at=closes,
            door_closes_at=door_closes if has_door else None,
            created_at=row["created_at"],  # type: ignore[arg-type]
            cancelled_by=row.get("cancelled_by"),  # type: ignore[arg-type]
            suggestion=_suggestion(row),
            answers_preview=_answers_preview(row),
            mentee_attendance_rate=(
                int(str(row["mentee_attendance_rate"]))
                if row.get("mentee_attendance_rate") is not None
                else None
            ),
            mentee_attendance_sessions=int(str(row.get("mentee_attendance_sessions") or 0)),
            refund_until=(starts_at - refunds.mentee_cancel_notice if confirmed else None),
            missed_reason_sent=bool(row.get("missed_reason_sent")),
            reminder_sent_at=row.get("reminder_sent_at"),  # type: ignore[arg-type]
            moved_to_meet_at=row.get("moved_to_meet_at"),  # type: ignore[arg-type]
        )


def _meet_invite_email(row: dict[str, object]) -> str | None:
    """The viewer's invited address on a Meet session (decision 357), by the
    rule the link `/join` hands over also reads."""
    viewer_email = row.get("viewer_email")
    return meet_invite_for(row["meeting_provider"], str(viewer_email) if viewer_email else None)


def _answers_preview(row: dict[str, object]) -> AnswerPreviewRead | None:
    preview = row.get("answers_preview")
    return AnswerPreviewRead.model_validate(preview) if preview is not None else None


def _suggestion(row: dict[str, object]) -> SuggestionRead | None:
    if row.get("suggestion_id") is None:
        return None
    booked = row.get("suggestion_booked_session_id")
    return SuggestionRead(
        id=str(row["suggestion_id"]),
        starts_at=row["suggestion_starts_at"],  # type: ignore[arg-type]
        duration_minutes=int(str(row["suggestion_duration_minutes"])),
        held_until=row["suggestion_held_until"],  # type: ignore[arg-type]
        status=str(row["suggestion_status"]),  # type: ignore[arg-type]
        booked_session_id=str(booked) if booked is not None else None,
    )


def party_of(
    row: dict[str, object],
    side: str,
    *,
    trouble_applies: bool = False,
    now: dt.datetime | None = None,
) -> PartyRead:
    """Assemble one side from the flat row the store returns.

    One function rather than the same four lines twice: a mentor and a mentee
    differ only by prefix, and two copies is where the mentee quietly stops
    getting the avatar somebody added to the mentor. The person fields come
    from `PersonBaseRead.fields_of`, which a chat's person reads too.
    """
    status = row.get(f"{side}_attendance_status")
    return PartyRead(
        **PersonBaseRead.fields_of(row, f"{side}_"),
        timezone=_text(row.get(f"{side}_timezone")),
        joined_at=row.get(f"{side}_joined_at"),  # type: ignore[arg-type]
        in_room_at=row.get(f"{side}_in_room_at"),  # type: ignore[arg-type]
        in_room=_flag(row.get(f"{side}_in_room")),
        entry_trouble=(
            has_entry_trouble(
                presses=int(str(row.get(f"{side}_entry_attempts") or 0)),
                pending_since=row.get(f"{side}_entry_pending_since"),  # type: ignore[arg-type]
                reported=_text(row.get(f"{side}_call_trouble")),
                in_room=bool(row.get(f"{side}_in_room")),
                now=now or dt.datetime.now(dt.UTC),
            )
            if trouble_applies
            else None
        ),
        # A missing participant row arrives as `None` and becomes `pending`,
        # which is the same answer as an unsettled row and the right one: both
        # mean *we do not know*, and only a settled row can say otherwise.
        attendance_status=(AttendanceStatus(str(status)) if status else AttendanceStatus.PENDING),
    )


def _flag(value: object) -> bool | None:
    """A nullable boolean column, kept nullable: `None` is *not reported*."""
    return None if value is None else bool(value)


def _text(value: object) -> str | None:
    return str(value) if value is not None else None


class SessionEventRead(BaseModel):
    """One transition in a session's history.

    Append-only and immutable: a row states what happened at a moment, and a
    fact that can be edited is not a log.
    """

    id: str
    from_status: SessionStatus | None = Field(
        default=None,
        description=(
            "The state before this transition. Null on the creation event, and "
            "on a migrated event whose prior state the legacy data cannot say."
        ),
    )
    to_status: SessionStatus
    actor_id: str | None = Field(
        default=None,
        description=(
            "Who caused it. **Null means no person did** — an expiry or "
            "no-show sweep — or that a migrated row records an action legacy "
            "did not attribute. Read it with `actor_type`."
        ),
    )
    actor_type: ActorType
    reason_code: SessionReasonCode | None = Field(
        default=None,
        description=(
            "The coded reason, which reporting groups by. Null where nothing "
            "was coded: booking, accepting, a session that ran or that both "
            "parties missed, a decline or cancel that offered another time "
            "instead, and every migrated event (legacy held only free text)."
        ),
    )
    reason_text: str | None = Field(
        default=None, description="What the person wrote. Visible to both parties."
    )
    created_at: dt.datetime

    @classmethod
    def from_row(cls, row: dict[str, object]) -> SessionEventRead:
        return cls(
            id=str(row["id"]),
            from_status=SessionStatus(str(row["from_status"])) if row["from_status"] else None,
            to_status=SessionStatus(str(row["to_status"])),
            actor_id=str(row["actor_id"]) if row["actor_id"] else None,
            actor_type=ActorType(str(row["actor_type"])),
            reason_code=(
                SessionReasonCode(str(row["reason_code"])) if row["reason_code"] else None
            ),
            reason_text=str(row["reason_text"]) if row["reason_text"] else None,
            created_at=row["created_at"],  # type: ignore[arg-type]
        )


class AnswerWrite(Normalised):
    """One answer to one intake question: exactly one of `text`, `option_ids`
    or `file_id`, whichever the question's type takes."""

    question_id: UUID
    text: str | None = Field(default=None, max_length=MAX_ANSWER_LENGTH)
    option_ids: list[UUID] | None = Field(default=None, max_length=MAX_OPTIONS)
    file_id: UUID | None = Field(
        default=None,
        description=(
            "For a `file_upload` question: the `file_id` `POST /me/intake-files` "
            "returned. Must be your own upload, not yet used in a booking; the "
            "booking links it, so it cannot answer a second one."
        ),
    )


class SessionBookingWrite(BaseModel):
    """What a mentee sends to book an hour.

    **No `mentor_id`, and no `duration_minutes`.** Both are properties of the
    offering, and accepting either would let a client send one that disagrees
    with it — a request with two answers and no rule for which wins. The mentor
    is derived from `session_type_id`, and the duration is snapshotted from the
    booking config at the moment of booking (settled decision #10's reasoning,
    applied to time rather than money).

    **No `status`.** Whether a booking is confirmed or waits for the mentor is
    the mentor's setting, not the mentee's request.
    """

    session_type_id: UUID = Field(
        description="Which of the mentor's offerings to book. The mentor follows from it."
    )
    starts_at: AwareDatetime = Field(
        description=(
            "**A UTC instant, and it must be one `/slots` currently offers** — "
            "exactly, to the second. Not a local time and not a date: the "
            "mentee and mentor are routinely in different zones, and a naive "
            "value has no single correct reading. A timezone-less string is "
            "refused rather than guessed at.\n\n"
            "Anything the grid does not offer is a `422`, whatever the reason: "
            "inside the notice window, outside the mentor's hours, on a blocked "
            "date, or already taken. The client's response to all four is the "
            "same — re-read `/slots`."
        )
    )
    topic: str | None = Field(default=None, max_length=200)
    booking_message: str | None = Field(
        default=None,
        max_length=2000,
        description="A note to the mentor. Visible to both parties, like every other message here.",
    )
    entry_point: Annotated[EntryPoint | None, BeforeValidator(entry_point_or_none)] = Field(
        default=None,
        description=(
            "Where in the app this booking began: `mentor_profile`, `explore`, "
            "`home`, `onboarding_guest` or `rebook_after_review`. For analytics "
            "only, and optional; a value outside the list is dropped rather "
            "than refused, so it never fails a booking. A move keeps its "
            "original's."
        ),
    )
    answers: list[AnswerWrite] = Field(
        default_factory=list,
        max_length=MAX_QUESTIONS,
        description=(
            "Answers to the offering's intake form (`SessionTypeRead.questions`), "
            "saved with the booking. `text` for a `free_text` question; "
            "`option_ids` for a `multi_choice` one — exactly one unless the "
            "question `allows_multiple`; on a help-area question these are ids from "
            "its `options` (service offerings the mentor helps with now); "
            "`file_id` for a `file_upload` one — upload "
            "the file first with `POST /me/intake-files`. Every required question "
            "must be answered, file questions included, as the public form's "
            "`is_required` says (false for a choice question with nothing to "
            "choose). Any problem is a `422` "
            "whose `errors` point at the answer (`/answers/2/option_ids`, "
            "`/answers/0/file_id`) or, for a missing required one, at `/answers`."
        ),
    )


class SessionMoveWrite(Normalised):
    """Where a mentee moves their session (decision 300), and what they tell the
    mentor. The session type, the topic and the intake carry over from the
    session moved; another session type is a new booking, since its form asks
    different questions."""

    starts_at: AwareDatetime = Field(
        description=(
            "The new start, a UTC instant that `/slots` currently offers for the "
            "session's own session type, exactly as for booking."
        )
    )
    message: str | None = Field(
        default=None,
        max_length=2000,
        description=(
            "A note to the mentor about the move. It becomes the new session's "
            "`booking_message`, which the mentor sees on the session and in its "
            "booking email, and the old session's `rescheduled` event's "
            "`reason_text`. Trimmed; absent or blank keeps the old session's "
            "`booking_message`."
        ),
    )


class SessionTransitionWrite(BaseModel):
    """Why a session was declined, withdrawn or cancelled.

    **The two are not one field**, per package D6 and `SessionReasonCode`'s own
    docstring: the text is what a person wrote and the code is what policy runs
    on. A free-text reason cannot answer "what share of mentor-side
    cancellations were scheduling conflicts" without somebody reading two
    hundred rows.

    **Which codes you may send depends on which side of the session you are
    on**, and a code you may not give is a `422` rather than a silently dropped
    field. Each side reports with its own vocabulary — a mentee cannot file a
    cancellation as `mentor_unavailable` — so what the codes count stays true.
    **A code never decides a refund**: that is decision 229, from the actor's
    side and the notice given. Each endpoint's description lists the codes each
    side may give, generated from the domain's table.

    **Accepting takes no body at all.** Agreeing explains itself, and a reason
    field on it would be one more thing for a client to send and for policy to
    have to ignore.
    """

    reason_code: SessionReasonCode | None = Field(
        default=None,
        description=(
            "The coded reason, which reporting groups by. **Required**, so the "
            "reasons can be analysed — `other` when none fits — except when "
            "offering another time with `suggested_starts_at`, where the offer is "
            "the answer. Missing where required is a `422` at `/reason_code`. "
            "Typed optional for that one exemption. Migrated events carry none, "
            "because legacy held only free text."
        ),
    )
    reason_text: str | None = Field(
        default=None,
        max_length=2000,
        description="What you want the other party to read. Visible to both of you.",
    )


#: Another time a mentor offers when declining or cancelling (#339). One type,
#: so the two bodies that carry it cannot describe it differently.
SuggestedStartsAt = Annotated[
    AwareDatetime | None,
    Field(
        description=(
            "**Mentors only.** Another time to offer the mentee instead (#339). "
            "Must be one `/slots` currently offers for this session's offering, "
            "exactly — anything else is a `422` at `/suggested_starts_at`, and "
            "so is a mentee sending it.\n\n"
            "The session still ends as it would have, refunded the same way; the "
            "suggestion is a separate offer. The time is **held for the mentee "
            "for two hours** — hidden from everyone else's slots and refused to "
            "anyone else's booking — and they book it with an ordinary `POST "
            "/sessions` at that time. They are emailed once, with both the news "
            "and the offer, and reminded thirty minutes before the hold lapses. "
            "The offer appears on this session as `suggestion`. **Offered on a "
            "decline, the time is approved in advance**: booking it confirms at "
            "once, even after the hold lapses. Offered on a cancel, it follows "
            "the mentor's usual approval setting."
        ),
    ),
]


class SessionDeclineWrite(SessionTransitionWrite):
    """Declining, which may offer another time instead (#339).

    Its own model for the reason cancelling has one: withdrawing binds the
    shared body, and a mentee taking back a request has no time to suggest.
    """

    suggested_starts_at: SuggestedStartsAt = None


class SessionCancellationWrite(SessionTransitionWrite):
    """Cancelling, which asks the mentor one extra thing.

    **Its own model rather than a field on the shared one.** All four
    transitions bind `SessionTransitionWrite`, and `accept` deliberately takes
    no body at all — putting `release_slot` there would give agreeing a field
    to send that policy then has to ignore, which that docstring names as the
    thing to avoid. Only cancelling asks, so only cancelling carries it.
    """

    release_slot: bool = Field(
        default=True,
        description=(
            "**Mentors only — a mentee's cancellation always frees the hour.** "
            "Whether you are still free at this time.\n\n"
            "`true` puts the hour back on your grid, which is the default "
            "because the two ways of being wrong are not equally visible: an "
            "hour offered when you are busy shows up as a booking you can "
            "decline, where an hour withheld when you are free shows up as "
            "nothing at all.\n\n"
            "`false` records an **availability exception** on your calendar for "
            "that time — a normal one, which you can see and remove alongside "
            "any other, and which applies to every offering rather than this "
            "one. It is not a hold: it says you are unavailable, not that the "
            "time is reserved for somebody."
        ),
    )

    suggested_starts_at: SuggestedStartsAt = None


class SessionAcceptedRead(BaseModel):
    """The mentor accepted a request."""

    accepted: bool = Field(description="Always true: the session is confirmed.")


class SessionDeclinedRead(BaseModel):
    """The mentor declined a request."""

    declined: bool = Field(description="Always true: the request is declined.")


class LegacySessionRead(BaseModel):
    """Where a legacy app room link now points."""

    session_id: UUID = Field(description="The session's id, for `/sessions/{id}`.")


class SessionWithdrawnRead(BaseModel):
    """The mentee withdrew a request."""

    withdrawn: bool = Field(description="Always true: the request is withdrawn.")


class SessionCancelledRead(BaseModel):
    """A confirmed session was cancelled."""

    cancelled: bool = Field(description="Always true: the session is cancelled.")


class MissedReasonWrite(Normalised):
    """Why you missed a session. Trimmed; a blank note is stored as none."""

    model_config = ConfigDict(extra="forbid")

    reason: MissedReason
    note: str | None = Field(
        default=None,
        max_length=NOTE_MAX_LENGTH,
        description="Anything you want to add, in your words. Read by EduFurther only.",
    )


class MissedReasonRead(BaseModel):
    """The reason as stored: what you sent, trimmed, and when."""

    reason: MissedReason
    note: str | None
    created_at: dt.datetime


class AdminMissedReasonRead(MissedReasonRead):
    """One party's reason, for an admin: who sent it and on which side."""

    user_id: UUID
    role: SessionParty


class RequestReminderWrite(Normalised):
    """A mentee's reminder to the mentor about a pending request. Trimmed."""

    model_config = ConfigDict(extra="forbid")

    message: str = Field(
        min_length=1,
        max_length=REMINDER_MESSAGE_MAX_LENGTH,
        description=(
            "What you want to say to the mentor, in your words. Sent to them in "
            f"the email. 1 to {REMINDER_MESSAGE_MAX_LENGTH} characters after trimming."
        ),
    )
