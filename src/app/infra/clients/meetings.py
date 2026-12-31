"""Making a room, and putting it on a calendar. Neither is wired.

Two adapters and a null one apiece, following ``hipolabs`` and the notification
clients beside this file: a concrete class per source, structurally
interchangeable, no ``Protocol`` declared.

**The Google side is now wired; the Daily side is the shape only.** Events are
written and removed against the platform's account, a mentor's consent is
exchanged and their free/busy read, and each is tested by asserting the
*request* rather than a stubbed return — which is where every defect in this
file has actually been. `DailyRooms` still ships as a shape whose orchestration
is tested against the null adapters.

**Two Google grants, and they are not the same grant.** Writing a session's
event uses **EduFurther's own account** — one stored refresh token in
configuration, no table, no consent from anybody (ADR 0012). Reading a mentor's
busy hours uses **that mentor's** ``calendar.freebusy`` grant, which is a row in
``calendar_connections`` and the consent flow beside it.

An earlier version of this docstring claimed the event writer was blocked on
that table. It never was, and acting on the belief would have meant building a
table to unblock something that needed nothing from it. The two are recorded
apart here because conflating them is a mistake this file has already made
once.

**The Daily side was blocked on a measurement, and most of it is now answered.**
`docs/daily-spike-guide.md` has the run. The record carries per-participant
``join_time`` and ``duration`` — two ends, so intervals, so co-presence — the
``user_id`` we mint round-trips verbatim, and there is **no lag at all**: the
record is readable during the call, which is the opposite of the Google
free/busy result.

The trap it did surface is ``ongoing``. A record read mid-call carries partial
durations, and the join window shuts fifteen minutes into a session that runs
thirty to ninety — so attendance and *co-presence* are two questions answerable
at two different times, and this adapter's reader has to know which it is
serving.

**Q1 and Q2 are answered, and both the way the design assumed.** A private
room refuses an untokened visitor — *"You are not allowed to join this
meeting"* — and ``nbf`` is enforced at the door, not merely recorded: *"This
meeting is not ready yet"*. Two different refusals, which is how the run is
known to have tested two things rather than one thing twice.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlencode
from uuid import UUID

import httpx

from app.core.config import Settings
from app.core.errors import UpstreamError, ValidationError
from app.domain.attendance import session_ends_at
from app.domain.availability import CALENDAR_REVOKED, UtcInterval
from app.domain.enums import ConferencingProvider
from app.infra.clients.daily_presence import (
    Sighting,
    Stay,
    UnreadableRecordsError,
    sightings_from_records,
    stays_from_records,
)
from app.infra.clients.shared_platforms import Reach, recipient_guard, withheld
from app.infra.http.client import shared

__all__ = [
    "FREEBUSY_SCOPE",
    "GOOGLE_CALENDAR_API",
    "GOOGLE_USERINFO_URL",
    "MENTOR_CALENDAR",
    "MENTOR_SCOPES",
    "CalendarAccessRevokedError",
    "CalendarEvent",
    "CalendarScopeNotGrantedError",
    "DailyRooms",
    "GoogleCalendar",
    "MeetingRoom",
    "NullCalendar",
    "NullRooms",
    "VenueUnavailableError",
    "access_token",
    "account_email",
    "consent_url",
    "exchange_code",
    "free_busy",
]

logger = logging.getLogger(__name__)

API_BASE = "https://api.daily.co/v1"

GOOGLE_CALENDAR_API = "https://www.googleapis.com/calendar/v3"
#: Google's public OAuth endpoint. Flagged as a credential by the secret
#: scanner because of the name; it is a URL every Google client uses.
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105

#: Long enough for a slow third party, short enough that a booking does not hang
#: on one. A room that fails to mint is recoverable; a request that never
#: answers is not.
TIMEOUT = httpx.Timeout(15.0)


#: A room or an event could not be created.
#:
#: **Now `core.UpstreamError`**, which is what makes it mappable: `api` may not
#: import `infra`, so while this class was defined here the transport layer
#: could not name it and every escape became a 500. The old name stays because
#: it reads better at the call sites — "the venue is unavailable" is what a room
#: provider failing actually means.
#:
#: The status is **502**, decided by the release that wired the consent
#: callback, which is the first path that lets one reach a client. Booking still
#: catches it and continues without a link: a session with no link is
#: recoverable, and refusing the booking because a third party was slow is not.
VenueUnavailableError = UpstreamError


def _refusal(exc: VenueUnavailableError) -> int | None:
    """The status a provider refused with, or ``None`` when it never answered."""
    cause = exc.__cause__
    return cause.response.status_code if isinstance(cause, httpx.HTTPStatusError) else None


@dataclass(frozen=True, slots=True)
class MeetingRoom:
    """A place to meet, and the provider's handle on it."""

    url: str
    #: `sessions.external_room_id`. Null for a venue we did not create — a
    #: custom URL has no provider-side object, and a Meet conference is
    #: identified by the calendar event rather than by a room.
    external_id: str | None = None


@dataclass(frozen=True, slots=True)
class CalendarEvent:
    """What the calendar gave back: the event's id, which is what a later Meet
    is patched onto (#384) and what a cancellation removes. No link: no event is
    made with a conference, so there is none to return."""

    external_id: str


class RoomsPort(Protocol):
    """What the session code needs of a room provider. `DailyRooms` and
    `NullRooms` both satisfy it, and mypy holds them to it through `rooms_for`."""

    def create(
        self, *, name: str, opens_at: dt.datetime, closes_at: dt.datetime
    ) -> MeetingRoom: ...

    def token_for(
        self,
        *,
        room: str,
        user_id: str,
        user_name: str,
        is_owner: bool,
        opens_at: dt.datetime,
        closes_at: dt.datetime,
        exit_url: str | None = None,
    ) -> str: ...

    def sightings(self, room: str) -> list[Sighting]: ...

    def stays(self, room: str) -> list[Stay]: ...


class CalendarPort(Protocol):
    """What the session code needs of the platform calendar (ADR 0012's
    CalendarPort). `GoogleCalendar` and `NullCalendar` both satisfy it."""

    def create_event(
        self,
        *,
        organiser_id: str,
        attendee_emails: Sequence[str],
        starts_at: dt.datetime,
        duration_minutes: int,
        summary: str,
        join_url: str | None,
    ) -> CalendarEvent | None: ...

    def add_conference(self, external_id: str, *, request_id: str) -> str: ...

    def cancel_event(self, external_id: str) -> None: ...


class NullRooms:
    """Creates nothing and says so. The default."""

    def sightings(self, room: str) -> list[Sighting]:
        """No provider configured, so no records to read. The caller treats this
        as unreadable, not empty, and waits its day before settling (#393)."""
        raise NotImplementedError("no room provider is configured")

    def stays(self, room: str) -> list[Stay]:
        """No records to measure from: the session keeps its booked minutes."""
        raise NotImplementedError("no room provider is configured")

    def create(self, *, name: str, opens_at: dt.datetime, closes_at: dt.datetime) -> MeetingRoom:
        raise VenueUnavailableError(
            f"no room provider configured — cannot create {name!r} "
            f"for {opens_at.isoformat()}-{closes_at.isoformat()}"
        )

    def token_for(
        self,
        *,
        room: str,
        user_id: str,
        user_name: str,
        is_owner: bool,
        opens_at: dt.datetime,
        closes_at: dt.datetime,
        exit_url: str | None = None,
    ) -> str:
        """A Daily room made while a key was set, asked for after it was removed:
        no door, which `/door` answers as such rather than as a 500."""
        del user_id, user_name, is_owner, opens_at, closes_at, exit_url
        raise VenueUnavailableError(f"no room provider configured — no token for {room!r}")


class DailyRooms:
    """Daily, and the spike has answered every question it was run for.

    Rooms are created ``private`` unconditionally — see the note on the spike
    below.

    Raises rather than returning a plausible object, because a room URL that
    leads nowhere is worse than a session with no link at all: the mentee
    arrives, finds nothing, and has no reason to think anything is wrong with
    the platform rather than with them.

    What the spike has since settled: the room accepts ``nbf`` and ``exp`` in
    ``properties`` and reflects them in ``config``, a meeting token carries
    ``room_name``, ``user_name``, ``user_id``, ``is_owner``, ``nbf`` and
    ``exp``, and the joined URL is ``<room url>?t=<token>``.

    **Every session room is private, always.** Not a per-session judgement and
    not a setting — there is no case for a public one, and the URL reaching a
    participant only through the platform is what makes the join a thing we can
    record. **Daily enforces it**, measured rather than assumed: an untokened
    visitor holding the room URL is refused with *"You are not allowed to join
    this meeting"*. So "nobody can join without the link we gave you" is a
    promise this platform can make rather than merely hope for.

    **``nbf`` is enforced at the door too** — *"This meeting is not ready yet"*
    — which settles the fork the spike was run for. Early joining is
    *impossible* on Daily and only *discouraged* on Meet, so the two venues are
    not equivalent and their copy cannot be either.

    That asymmetry is the useful part. A Daily session has two layers: the link
    is withheld until the join window **and** the door is shut. A Meet session
    has one, because a Meet link admits anybody holding it at any time — which
    is exactly why links are withheld rather than emailed in advance.

    **A webhook belongs beside this, not instead of it.** ``GET /meetings``
    settles a finished session and the hourly sweep loses nobody, because the
    record accumulates. It cannot make a *waiting* screen true: the arrival a
    participant sees today is our own Join press, which records an intention, so
    somebody who presses it and never reaches the room leaves the other party
    looking at a lie. ``participant.joined`` and ``participant.left`` are what
    fix that, and they bring a public endpoint, signature verification and
    tolerance for retries and out-of-order delivery with them.
    """

    def __init__(self, api_key: str, client: httpx.Client | None = None) -> None:
        # The process's shared client (#370), with the key on each request:
        # one set on a shared client would be every adapter's.
        self._client = client or shared(TIMEOUT)
        self._auth = {"Authorization": f"Bearer {api_key}"}

    def create(self, *, name: str, opens_at: dt.datetime, closes_at: dt.datetime) -> MeetingRoom:
        """A private room that exists between the two instants and no longer.

        ``nbf`` and ``exp`` are the room's own gate, and Daily **enforces**
        them: a tokened participant arriving early is refused with *"This
        meeting is not ready yet"*. So "the room is shut until the join window
        before" is a promise rather than a request.

        Both ``nbf``s are set together — one on the room, one on the token — so
        the measurement covers the pair. Which of the two does the refusing is
        untested and does not matter while both are set.

        **The returned URL is not a door.** A private room refuses anybody
        without a token, so this is the room's address and `token_for` is what
        opens it — which is the whole point of not publishing the link.

        **Safe to repeat**: a name already taken gives back the room that has it.
        """
        gate = {"nbf": int(opens_at.timestamp()), "exp": int(closes_at.timestamp())}
        try:
            room = self._post(
                "/rooms",
                {
                    "name": name,
                    "privacy": "private",
                    "properties": {
                        **gate,
                        # So a refused join is visibly refused rather than a blank
                        # page the participant has to interpret.
                        "enable_prejoin_ui": True,
                        # Stated rather than left to the domain default (owner,
                        # 2026-11-22): sharing a document is half of mentoring.
                        "enable_screenshare": True,
                    },
                },
            )
        except VenueUnavailableError as exc:
            room = self._already_made(name, exc, gate=gate)
        return MeetingRoom(url=str(room["url"]), external_id=str(room.get("name") or name))

    def _already_made(
        self, name: str, refused: VenueUnavailableError, *, gate: dict[str, int]
    ) -> dict[str, Any]:
        """The private room an earlier try made under ``name``, or ``refused`` again.

        Daily answers a taken name with the `400` it gives any bad request, and
        documents its wording as subject to change, so the room itself is the
        evidence. A public one is never used: its URL alone lets anybody in. Nor
        is one open at other hours, which would shut both parties out.
        """
        if _refusal(refused) != httpx.codes.BAD_REQUEST:
            raise refused
        try:
            room = self._call("GET", f"/rooms/{name}")
        except VenueUnavailableError:
            raise refused from refused.__cause__
        config = room.get("config") or {}
        if room.get("privacy") != "private" or gate != {key: config.get(key) for key in gate}:
            raise refused
        return room

    def token_for(
        self,
        *,
        room: str,
        user_id: str,
        user_name: str,
        is_owner: bool,
        opens_at: dt.datetime,
        closes_at: dt.datetime,
        exit_url: str | None = None,
    ) -> str:
        """A short-lived credential for one person, minted when they ask.

        **Never stored.** A meeting token is a bearer credential for a live
        room, so keeping one on the session would put two of them in the
        database and in every backup — and they would outlive the reason they
        were made. Minting on demand costs one request at the moment somebody
        is already waiting for a page.

        ``user_id`` is our own `users.id`, which the spike measured coming back
        verbatim on the meeting record. That is what makes attendance
        attributable without a second lookup table.
        """
        minted = self._post(
            "/meeting-tokens",
            {
                "properties": {
                    "room_name": room,
                    "user_id": user_id,
                    "user_name": user_name,
                    # The mentor hosts. On Daily an owner can admit, mute and
                    # end — which is the mentor's role and not the mentee's.
                    "is_owner": is_owner,
                    "nbf": int(opens_at.timestamp()),
                    "exp": int(closes_at.timestamp()),
                    # On the token too, so a room made before the room-level
                    # setting still lets this person share.
                    "enable_screenshare": True,
                    # Where Daily sends this person when they leave the call
                    # (`domain.meetings.call_exit_url`); unset, Daily's own page.
                    **({"redirect_on_meeting_exit": exit_url} if exit_url else {}),
                }
            },
        )
        return str(minted["token"])

    def sightings(self, room: str) -> list[Sighting]:
        """Everyone Daily's meeting records saw in ``room`` (#382): the
        settlement's check on any party a webhook did not report. A failure is
        `VenueUnavailableError`, so the caller can wait rather than settle on
        silence."""
        try:
            return sightings_from_records(room, self._records(room))
        except UnreadableRecordsError as exc:
            raise VenueUnavailableError(f"daily /meetings unreadable: {exc}") from exc

    def stays(self, room: str) -> list[Stay]:
        """How long each person was in ``room``, once every meeting in it has
        ended: measured minutes (Integrations PRD, 2026-10-21). A meeting still
        going, like any unreadable body, is `VenueUnavailableError`."""
        try:
            return stays_from_records(room, self._records(room))
        except UnreadableRecordsError as exc:
            raise VenueUnavailableError(f"daily /meetings unreadable: {exc}") from exc

    def _records(self, room: str) -> dict[str, Any]:
        # A room is one session, so a hundred meetings is a hundred rejoins: a
        # page this size makes a partial one a fault, which the parser refuses.
        return self._call("GET", "/meetings", params={"room": room, "limit": "100"})

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._call("POST", path, json=body)

    def _call(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """One place where a Daily failure becomes ours.

        Every network error and every non-2xx becomes `VenueUnavailableError`,
        because the caller's decision is the same for all of them: carry on
        without a venue rather than fail the booking. Letting `httpx` raise
        would make a third party's bad afternoon into a 500 on a request that
        had already done the thing the user asked for.
        """
        try:
            response = self._client.request(
                method, f"{API_BASE}{path}", json=json, params=params, headers=self._auth
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise VenueUnavailableError(f"daily {path} failed: {exc}") from exc
        if not isinstance(payload, dict):
            raise VenueUnavailableError(f"daily {path} returned {type(payload).__name__}")
        return payload


class NullCalendar:
    """Writes no event and returns nothing. The default, and the honest one.

    Returning ``None`` rather than raising, and the asymmetry with `NullRooms`
    is deliberate: a session with no calendar event is the state every session
    is in today and nothing is broken by it, where a session with no *room* is a
    session nobody can attend.
    """

    def create_event(
        self,
        *,
        organiser_id: str,
        attendee_emails: Sequence[str],
        starts_at: dt.datetime,
        duration_minutes: int,
        summary: str,
        join_url: str | None,
    ) -> CalendarEvent | None:
        # Every argument is named and unused on purpose: the signature is the
        # contract the orchestration is written against, and trimming it to what
        # a null implementation happens to touch would make the real adapter's
        # arrival a signature change at every call site.
        del attendee_emails, duration_minutes, summary, join_url
        logger.info(
            "no calendar configured; not writing an event for %s at %s",
            organiser_id,
            starts_at.isoformat(),
        )
        return None

    def add_conference(self, external_id: str, *, request_id: str) -> str:
        """Unreachable in practice, since no event was made to patch; raised
        rather than returning nothing, as `NullRooms` does for a room."""
        del request_id
        raise NotImplementedError(f"no calendar configured; no Meet for event {external_id}")

    def cancel_event(self, external_id: str) -> None:
        logger.info("no calendar configured; not removing event %s", external_id)


#: How many times a `pending` conference is read again, and how far apart.
#: Google creates conferences asynchronously, and this runs inside a request
#: (the last reminder's callback, or a press of Join), so the wait is bounded:
#: five seconds, after which the caller treats it as a venue failure and the
#: next press of Join tries again.
CONFERENCE_POLLS = 5
CONFERENCE_POLL_SECONDS = 1.0


def _conference_status(event: dict[str, Any]) -> str | None:
    """The conference's creation status: `pending`, `success` or `failure`."""
    request = event.get("conferenceData", {}).get("createRequest", {})
    status = request.get("status", {}).get("statusCode")
    return str(status) if status else None


class _TokenCache:
    """The platform calendar's access tokens, held for the process (#421).

    **Here rather than on the adapter**, because `calendar_for` builds an
    adapter per call: a token cached on the instance was exchanged again before
    every accept, cancel, expiry, Meet-link add and runner tick.

    **Keyed on what the token is minted from**: the client id and a SHA-256 of
    the secret and refresh token, so no credential is held in a second place.
    The calendar id is not in the key; the token is the grant's, not the
    calendar's.

    **A minute of headroom, on a monotonic clock.** Google's tokens last an
    hour, and one that expires between the check and the call fails like a
    permissions problem. A wall-clock step must not keep a dead token or drop a
    live one.

    **Single-flight per grant.** Adapters run in `to_thread` workers, so callers
    finding no token together would each exchange one. Each grant has its own
    lock, held across its exchange, so a slow token endpoint for one grant never
    holds up another; the short lock over the dict only finds or makes it. After
    a failed exchange the waiters on that grant each try in turn, which is
    serial but bounded by the callers already waiting.

    **Expired entries are dropped** on every lookup, so a rotated refresh token
    does not leave its old grant behind. An entry dropped just as a caller is
    about to refresh it costs at most one extra exchange.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._grants: dict[tuple[str, str], _Grant] = {}
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._grants)

    @staticmethod
    def key(client_id: str, client_secret: str, refresh_token: str) -> tuple[str, str]:
        grant = hashlib.sha256(f"{client_secret}\0{refresh_token}".encode()).hexdigest()
        return client_id, grant

    def get(
        self, key: tuple[str, str], exchange: Callable[[], tuple[str, int]]
    ) -> tuple[str, bool]:
        """The grant's live token, and whether it was exchanged for this call."""
        grant = self._grant(key)
        with grant.lock:
            if grant.token and self._clock() < grant.expires:
                return grant.token, False
            token, lifetime = exchange()
            grant.token, grant.expires = token, self._clock() + lifetime - 60
            return token, True

    def forget(self, key: tuple[str, str], token: str) -> None:
        """Drop `token` if it is still the one held: another thread may already
        have replaced it with a good one."""
        grant = self._grant(key)
        with grant.lock:
            if grant.token == token:
                grant.token = None

    def _grant(self, key: tuple[str, str]) -> _Grant:
        now = self._clock()
        with self._lock:
            # A locked grant is mid-exchange, and its expiry is not yet set.
            for stale in [
                k
                for k, g in self._grants.items()
                if k != key and g.expires <= now and not g.lock.locked()
            ]:
                del self._grants[stale]
            return self._grants.setdefault(key, _Grant())


@dataclass
class _Grant:
    """One grant's token and the lock its exchange runs under."""

    token: str | None = None
    expires: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock)


_tokens = _TokenCache()


#: The private property that ties an event to its session.
SESSION_PROPERTY = "edufurther_session_id"


def event_id(session_id: str) -> str:
    """The id of a session's calendar event: the session's own, written the way
    Google takes a caller's id (lowercase `a` to `v` and digits, 5 or more)."""
    return UUID(session_id).hex


def _second(event: dict[str, Any], edge: str) -> int | None:
    """The second an event starts or ends. Google answers in the calendar's own
    offset and drops fractions of a second (measured), so seconds are compared,
    never text; an all-day event has none."""
    value = (event.get(edge) or {}).get("dateTime")
    return int(dt.datetime.fromisoformat(value).timestamp()) if value else None


class GoogleCalendar:
    """The platform's own Google account, creating the event and inviting both
    parties.

    **Plain REST rather than the Google SDK.** `google-api-python-client` brings
    a discovery mechanism and a large dependency tree to do what two POSTs do —
    exchange a refresh token, insert an event — and the spike proved the shape
    of both. `DailyRooms` beside it works the same way, so one reader learns one
    pattern.

    **Two things measured rather than assumed, and both are traps.**

    ``conferenceDataVersion=1`` is mandatory when a Meet link is wanted. Without
    it the API accepts the write and **silently drops** ``conferenceData``,
    which is indistinguishable from a permissions refusal unless you read the
    response — so this asserts the link came back rather than trusting a 200.

    Free/busy is **eventually consistent**: a write followed immediately by a
    read returns empty. Nothing here reads it, and that is why `POST /sessions`
    checks the slot grid before writing and lets the exclusion constraint be the
    authority.
    """

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        calendar_id: str = "primary",
        client: httpx.Client | None = None,
        reaches: Reach | None = None,
    ) -> None:
        self._reaches = reaches
        self._client_id = client_id
        self._client_secret = client_secret
        self._refresh_token = refresh_token
        self._calendar_id = calendar_id
        self._client = client or shared(TIMEOUT)
        self._token_key = _TokenCache.key(client_id, client_secret, refresh_token)

    def create_event(
        self,
        *,
        organiser_id: str,
        attendee_emails: Sequence[str],
        starts_at: dt.datetime,
        duration_minutes: int,
        summary: str,
        join_url: str | None,
    ) -> CalendarEvent | None:
        """One event, every party invited, and **no conference, for any venue**.

        A Meet is patched on later by :meth:`add_conference` (#384): asked for
        here, its link would sit on both calendars from the moment of booking, a
        way in that skips the session page where Join is recorded. For Daily or
        a custom venue it would be a second link, and the guest clicks whichever
        their calendar renders first.

        **`join_url` is the session page, never a venue's own URL** (#389). The
        page is where Join is pressed and recorded, and it stays safe whatever
        later happens to the session. A Daily room's URL used to go here, and
        a bare room URL is refused without a token. It sits in the description
        rather than the location, which some clients render as a map pin.

        **Safe to repeat**: the id is the session's (`event_id`), so Google
        refuses a second one and the first is read back, inviting nobody again.
        """
        ends_at = session_ends_at(starts_at, duration_minutes)
        body: dict[str, Any] = {
            "id": event_id(organiser_id),
            "summary": summary,
            "start": {"dateTime": starts_at.isoformat()},
            "end": {"dateTime": ends_at.isoformat()},
            # **Every party, and neither completes an OAuth flow** (settled
            # decision #15). Meet admits without knocking only the addresses
            # invited (ADR 0012 §4), so a party left off knocks on a call whose
            # only admitter, this account, is never in it. A missing address is
            # left off rather than sent empty.
            # Outside production, only listed addresses (decision 378): Google
            # puts the event on a guest's calendar whatever `sendUpdates` says.
            "attendees": [{"email": email} for email in self._guests(attendee_emails)],
            # **Invited, not introduced.** Google defaults both to true: guests
            # would see each other's personal addresses, which the API itself
            # withholds, and either could add a third person, who on Meet joins
            # without knocking. Owner, 2026-10-08, from the #389 security review.
            "guestsCanSeeOtherGuests": False,
            "guestsCanInviteOthers": False,
            "extendedProperties": {"private": {SESSION_PROPERTY: organiser_id}},
        }
        if join_url:
            body["description"] = f"Join here: {join_url}"
        try:
            event = self._call(
                "POST",
                f"/calendars/{self._calendar_id}/events",
                params={"sendUpdates": "all"},
                json=body,
            )
        except VenueUnavailableError as exc:
            event = self._already_made(organiser_id, exc, hours=(starts_at, ends_at))
        return CalendarEvent(external_id=str(event["id"]))

    def _already_made(
        self,
        organiser_id: str,
        refused: VenueUnavailableError,
        *,
        hours: tuple[dt.datetime, dt.datetime],
    ) -> dict[str, Any]:
        """The live event an earlier try made for this session, or ``refused`` again.

        A removed event keeps its id for good and reads back `cancelled`: it is
        on nobody's calendar, so it is no answer. Nor is one at other hours,
        which tells both parties the wrong time. The session on it is checked
        because this calendar is shared by whatever else writes to it."""
        if _refusal(refused) != httpx.codes.CONFLICT:
            raise refused
        try:
            event = self._call("GET", self._event_path(event_id(organiser_id)))
        except VenueUnavailableError:
            raise refused from refused.__cause__
        private = event.get("extendedProperties", {}).get("private", {})
        if (
            event.get("status") == "cancelled"
            or private.get(SESSION_PROPERTY) != organiser_id
            or [_second(event, "start"), _second(event, "end")]
            != [int(at.timestamp()) for at in hours]
        ):
            raise refused
        return event

    def _event_path(self, external_id: str) -> str:
        return f"/calendars/{self._calendar_id}/events/{external_id}"

    def add_conference(self, external_id: str, *, request_id: str) -> str:
        """Patch a Meet onto an existing event and return its link (#384).

        **Three parameters, each a trap.** ``conferenceDataVersion=1``, or Google
        accepts the write and silently drops the conference (measured, ADR 0012
        spike). ``sendUpdates=none``, or every guest is emailed a second time
        minutes before the session. And ``request_id`` is the caller's: Google
        ignores a create request whose id it has seen, so a retry, or two
        parties pressing Join at once, is the same Meet rather than a second.

        **Read before writing.** A second patch a second after the first is
        refused, ``403 Rate Limit Exceeded`` (measured on #402's spike), so a
        Meet already on the event, or one already being made, is used rather
        than requested again: two parties pressing Join together, or the
        reminder firing just after a press, all get the one link.

        **Created asynchronously**, in Google's words: the answer can be
        ``pending``, so the event is read again, a bounded number of times.
        No link at the end, whether refused, still pending or a ``success``
        without one, is :class:`VenueUnavailableError`.
        """
        path = self._event_path(external_id)
        version = {"conferenceDataVersion": "1"}
        event = self._call("GET", path, params=version)
        if not event.get("hangoutLink") and _conference_status(event) != "pending":
            event = self._call(
                "PATCH",
                path,
                params=version | {"sendUpdates": "none"},
                json={
                    "conferenceData": {
                        "createRequest": {
                            "requestId": request_id,
                            "conferenceSolutionKey": {"type": "hangoutsMeet"},
                        }
                    }
                },
            )
        for _ in range(CONFERENCE_POLLS):
            if _conference_status(event) != "pending":
                break
            time.sleep(CONFERENCE_POLL_SECONDS)
            event = self._call("GET", path, params=version)
        # The link is the evidence: Google sets it only on a conference that
        # succeeded, so refused, still pending and a bare `success` all lack it.
        link = event.get("hangoutLink")
        if not link:
            raise VenueUnavailableError(
                f"google gave event {external_id} no Meet "
                f"(conference {_conference_status(event) or 'missing'})"
            )
        return str(link)

    def cancel_event(self, external_id: str) -> None:
        """Remove the event, so a called-off session leaves both calendars.

        **Deleting rather than marking cancelled.** Google's `status:
        "cancelled"` leaves a struck-through entry in the invitee's calendar,
        which is arguably more informative and is also a thing they cannot get
        rid of.

        **`sendUpdates=all`, matching `create_event`.** These are one pair and
        were briefly not: the invitation notified and the cancellation did not,
        so a meeting a mentee had accepted simply vanished from their calendar
        with nothing said. Letting Google announce one end of a booking and not
        the other is the worst of both arrangements — a duplicate message is
        noise, where a silent disappearance is a mentee turning up to a session
        that is not happening.

        The platform's own notification is not an argument against this. It is
        equally an argument against notifying on the invitation, and that is not
        what the code does; whichever way it goes, both ends should agree.

        A `410` is success: the event is already gone, which is the state this
        method exists to reach.

        **Outside production, `sendUpdates=none`** (decision 378): an event made
        before the guard can still name an unlisted guest, and nothing is read
        first to check, so it fails closed and listed testers get no
        cancellation email.
        """
        try:
            self._call(
                "DELETE",
                self._event_path(external_id),
                params={"sendUpdates": "all" if self._reaches is None else "none"},
            )
        except VenueUnavailableError as exc:
            # The status, never the message: the event id is in the message.
            if _refusal(exc) in (httpx.codes.NOT_FOUND, httpx.codes.GONE):
                return
            raise

    def _guests(self, emails: Sequence[str]) -> list[str]:
        """The addresses invited: every one given, a blank left off, and outside
        production only those `recipient_guard` passes (decision 378)."""
        return [
            email
            for email in emails
            if email and not withheld(self._reaches, email, "google_calendar", "invite")
        ]

    def _access_token(self) -> tuple[str, bool]:
        """This grant's access token from the process cache (`_TokenCache`),
        and whether it was exchanged for this call."""
        return _tokens.get(
            self._token_key,
            lambda: access_token(
                client_id=self._client_id,
                client_secret=self._client_secret,
                refresh_token=self._refresh_token,
                client=self._client,
            ),
        )

    def _call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """One place where a Google failure becomes ours.

        Every network error and every non-2xx becomes `VenueUnavailableError`,
        for the reason `DailyRooms` gives: the caller's decision is the same for
        all of them, and a third party's bad afternoon must not become a 500 on
        a request that has already done what the user asked.

        **A `401` on a cached token drops it and retries once.** The token
        outlives this instance (#421), so one revoked or rotated early would
        otherwise fail every call for up to an hour, and a dead grant would go
        unreported until it expired. The fresh exchange is what raises
        `CalendarAccessRevokedError`. A `401` on a token just exchanged, or a
        second one, fails like any non-2xx.
        """

        def send(token: str) -> httpx.Response:
            return self._client.request(
                method,
                f"{GOOGLE_CALENDAR_API}{path}",
                params=params,
                json=json,
                headers={"Authorization": f"Bearer {token}"},
            )

        try:
            token, exchanged = self._access_token()
            response = send(token)
            if response.status_code == httpx.codes.UNAUTHORIZED and not exchanged:
                _tokens.forget(self._token_key, token)
                response = send(self._access_token()[0])
            response.raise_for_status()
            if not response.content:
                return {}
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise VenueUnavailableError(f"google {method} {path} failed: {exc}") from exc
        if not isinstance(payload, dict):
            raise VenueUnavailableError(f"google {path} returned {type(payload).__name__}")
        return payload


class CalendarScopeNotGrantedError(ValidationError):
    """The mentor completed a consent without granting the calendar permission.

    **A caller condition, not an upstream failure**, which is why this is a
    `ValidationError` and answers `422` rather than joining the `502` family: the
    mentor chose, Google did exactly as asked, and nothing is broken. Retrying
    the same consent unchanged would produce the same result, so a `502` would
    invite precisely the wrong response.

    **Why it is refused rather than stored.** Google's granular permissions put
    the calendar permission behind its own checkbox, one step after the account
    screen, so completing a consent that grants `openid email` alone is the
    default path for anybody who clicks through. A grant like that stores as
    `active` with an account email beside it and a credential that can never read
    a calendar — and the failure is invisible, because a scope `403` is a
    transient upstream error, so `record_failure` never runs and the health sweep
    never marks the row. The mentor sees "Connected", their availability
    subtracts nothing, and no part of the system disagrees.

    So the refusal is the only place this is catchable at all.
    """


class CalendarAccessRevokedError(UpstreamError):
    """The mentor's grant is dead, and retrying will not revive it.

    **Separated from every other upstream failure because the response differs.**
    A timeout, a 503 or a rate limit means *ask again later* and the connection
    is fine; `invalid_grant` means the mentor revoked us in their Google
    settings, or the token aged out unused, and every future call fails
    identically. Treating the two alike would either re-consent a mentor over a
    blip, or leave a dead connection retrying silently forever.

    Google says this the same way in both cases — a `400` carrying
    ``"error": "invalid_grant"`` — so the distinction is made here, at the one
    place that can see the body.
    """


def require_calendar_scope(tokens: dict[str, Any]) -> None:
    """Refuse a grant that did not include `calendar.freebusy`.

    **One function, two callers**, which is the same arrangement the
    refresh-token check has and for a sharper reason: `exchange_code` is
    swappable through `app.state`, so a check living only there is absent from
    every deployment and every test that wires a different exchange. An
    integration test caught exactly that — the refusal passed in the adapter's
    own unit tests and the API answered `200`.

    **Membership, never equality.** The set Google returns is not the set we
    asked for: it expands `email` into `userinfo.email`, keeps both, and orders
    them its own way. A comparison against `MENTOR_SCOPES` would refuse every
    real consent.

    **A missing `scope` is accepted.** Google sends it on a code exchange, but
    refusing its absence would turn a change in response shape into every mentor
    being unable to connect. This answers only what it can: *was the calendar
    permission explicitly withheld.*
    """
    granted = str(tokens.get("scope") or "")
    if granted and FREEBUSY_SCOPE not in granted.split():
        # **No `field_errors`.** This is a refusal about the request as a whole,
        # which is what `ValidationError` without them means. The callback is a
        # `GET` carrying only `code` and `state`, so there is no `/scope` field
        # to point at — the module's convention for a non-body parameter is
        # `/query/<name>`, and a pointer to a field the request does not have
        # resolves to nothing in any client that follows it.
        raise CalendarScopeNotGrantedError(
            "your Google account was connected but permission to see your "
            "availability was not granted, so no calendar was connected — "
            "start again and allow the availability permission"
        )


def access_token(
    *, client_id: str, client_secret: str, refresh_token: str, client: httpx.Client
) -> tuple[str, int]:
    """Exchange a refresh token for an access token and its lifetime.

    **One implementation, two callers**: the platform's own calendar refreshes
    its single configured token, and a mentor's free/busy read refreshes theirs.
    Non-negotiable #8 — a second copy of this is a second place for the grant
    type or the parameter names to be wrong, and the copy that drifts is the one
    nobody exercises.

    Raises :class:`CalendarAccessRevokedError` for `invalid_grant`, so a caller can
    tell a dead grant from a bad afternoon.
    """
    try:
        response = client.post(
            GOOGLE_TOKEN_URL,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )
    except httpx.HTTPError as exc:
        raise VenueUnavailableError(f"google token refresh failed: {exc}") from exc

    if response.status_code == httpx.codes.BAD_REQUEST and "invalid_grant" in response.text:
        raise CalendarAccessRevokedError(CALENDAR_REVOKED)

    try:
        response.raise_for_status()
        payload = response.json()
        # A 200 without a usable token is Google failing: a `KeyError` or
        # `TypeError` here escaped every caller's handling as a 500.
        if not isinstance(payload, dict) or not payload.get("access_token"):
            raise ValueError("the answer carries no access_token")
        return str(payload["access_token"]), int(payload.get("expires_in", 3600))
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        raise VenueUnavailableError(f"google token refresh failed: {exc}") from exc


#: The one scope a mentor is asked for. ADR 0012 narrowed the ask to this
#: deliberately: it is the least Google offers, and the consent screen then says
#: exactly one thing — *"View your availability in your calendars."*
#:
#: **Not `calendar.app.created`**, which is the platform account's own grant and
#: is configuration rather than consent. Conflating the two is what made an
#: earlier docstring claim the event writer needed a per-mentor table.
FREEBUSY_SCOPE = "https://www.googleapis.com/auth/calendar.freebusy"

#: What a mentor is actually asked for, and the single source for it.
#:
#: **`openid email` beside the calendar scope, added 2026-10-06** — amending ADR
#: 0012 while it was still `Proposed`, so this is an amendment rather than a
#: reversal of a settled decision.
#:
#: The narrow ask was never about the *count* of scopes; it was about not asking
#: for anything sensitive. These two are non-sensitive, so they cannot be the
#: most sensitive scope in the set, and Google sets an app's verification
#: requirement by the most sensitive scope it requests. Whatever tier
#: `calendar.freebusy` turns out to sit in, the increment changes it not at all.
#: The entire cost is one more line on a screen that already asks for
#: availability: *"See your primary Google Account email address."*
#:
#: What it buys is the thing `calendar.freebusy` cannot answer — **which account
#: a mentor connected**. `calendarList.list` is outside the scope, so there is
#: no second route to the name, and without it a mentor who authorised the wrong
#: Google account has nothing on the page telling them so.
#:
#: **Widened at the only moment it was free.** A scope change does not
#: retro-fit: a mentor who consented to less has no email in their token and
#: gets one only by consenting again. When this changed, no environment had a
#: client configured and nobody had connected anything, so it cost nothing. The
#: same change after mentors connect costs every one of them a re-consent, which
#: is the step most likely to make somebody abandon an integration.
MENTOR_SCOPES = f"openid email {FREEBUSY_SCOPE}"

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"

#: Where the account's own email is read from, with the access token the consent
#: just produced.
#:
#: **Not the `id_token`, deliberately.** The grant now returns one, and reading
#: the email straight out of its payload would mean either verifying its
#: signature — a JWT library, Google's keys and their rotation, on the calendar
#: path — or trusting it unverified. Google's own documentation says to verify an
#: ID token's signature and recommends a library for production; the exemption
#: often assumed for a token fetched directly from the token endpoint is not
#: something their docs state, so it is not relied on here.
#:
#: This endpoint needs none of that: an ordinary authenticated call with a token
#: Google issued us seconds earlier, once per connection.
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"


def consent_url(*, client_id: str, redirect_uri: str, state: str) -> str:
    """Where to send a mentor to grant free/busy access and name their account.

    ``access_type=offline`` with ``prompt=consent`` because we need a **refresh**
    token and Google issues one only on a fresh grant — a mentor who has
    consented before otherwise comes back with an access token that dies in an
    hour, and the connection appears to work until it silently does not.

    ``include_granted_scopes`` is deliberately absent: it would let a previous
    grant widen this one, and the whole point of the narrow ask is that the
    consent screen says exactly what it says.

    The scopes are `MENTOR_SCOPES`, which explains why there are three.
    """
    query = urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": MENTOR_SCOPES,
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
        }
    )
    return f"{GOOGLE_AUTH_URL}?{query}"


def account_email(*, token: str, client: httpx.Client | None = None) -> str | None:
    """The email of the Google account a mentor just connected, or ``None``.

    **Never raises, and that is the design.** By the time this is called the
    mentor has completed a consent and Google has issued a refresh token — the
    connection is made. Reading the address that labels it is a convenience, so
    a 503, a timeout, a body that is not JSON, or a response with no `email`
    claim all answer ``None`` and the grant is stored without a name. The
    alternative is a `502` for a consent that succeeded, telling a mentor
    nothing worked while their calendar is connected.

    So `external_account_email` being null means *we could not read it*, not
    *there isn't one* — the same value an older grant carries, which is why the
    read model documents null as "not known" rather than as a state.

    **Not the `id_token`.** See `GOOGLE_USERINFO_URL` for why this is an
    ordinary authenticated call rather than a JWT to verify.

    The parameter is `token` rather than `access_token` deliberately: this module
    already has an `access_token()` function, and a parameter of that name
    shadows it inside this body. Nothing calls it here today, which is exactly
    what makes the trap worth closing now — `bubble_id` shadowed a local the same
    way in the M4 transform and raised `UnboundLocalError` far from the edit.
    """
    if not token:
        # Nothing to ask with. Returned rather than attempted, so a caller that
        # lost the token does not spend a round trip discovering it.
        return None
    http = client or shared(TIMEOUT)
    try:
        response = http.get(GOOGLE_USERINFO_URL, headers={"Authorization": f"Bearer {token}"})
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.info("the connected account could not be named: %s", exc)
        return None
    if not isinstance(payload, dict):
        return None
    found = payload.get("email")
    # `str()` would turn a missing claim into the string "None", which is worse
    # than null: it reaches a mentor's page as text.
    return str(found) if isinstance(found, str) and found else None


#: The mentor's own calendar, always. **Never `google_calendar_id`** — that
#: setting names a calendar on *EduFurther's* account, and pointing a mentor's
#: free/busy read at it would subtract the platform's own bookings from every
#: mentor's availability. The two settings look interchangeable and are not.
MENTOR_CALENDAR = "primary"


def free_busy(
    *,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    start: dt.datetime,
    end: dt.datetime,
    client: httpx.Client | None = None,
) -> tuple[UtcInterval, ...]:
    """When this mentor is busy in their own calendar, over ``[start, end)``.

    **One request for the whole span, not one per day.** `freeBusy` takes a
    range, and a call per day would turn a 56-day grid render into 56 round
    trips against a third party on an endpoint that takes no token.

    **Times, never contents.** The scope grants exactly this: the response is
    opaque intervals, so nothing here can learn what a mentor is doing — which
    is what made the narrow ask defensible to them in the first place.

    Returns intervals for :func:`app.domain.availability.bookable` to subtract.
    An empty tuple means *free*, and is not the same as a failed read — the
    caller distinguishes those, because this raises rather than returning empty
    on failure.
    """
    http = client or shared(TIMEOUT)
    token, _ = access_token(
        client_id=client_id,
        client_secret=client_secret,
        refresh_token=refresh_token,
        client=http,
    )
    try:
        response = http.post(
            f"{GOOGLE_CALENDAR_API}/freeBusy",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "timeMin": start.isoformat(),
                "timeMax": end.isoformat(),
                "items": [{"id": MENTOR_CALENDAR}],
            },
        )
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise VenueUnavailableError(f"google freeBusy failed: {exc}") from exc

    if not isinstance(payload, dict):
        raise VenueUnavailableError(f"google freeBusy returned {type(payload).__name__}")

    calendar = payload.get("calendars", {}).get(MENTOR_CALENDAR, {})
    # **A per-calendar error is a failure, not an empty calendar.** `freeBusy`
    # answers 200 with the trouble reported inside the body — a revoked grant
    # arrives here as `{"errors": [{"reason": "notFound"}]}` rather than as a
    # status code, and reading past it would report a mentor with a full diary
    # as completely free.
    if calendar.get("errors"):
        raise VenueUnavailableError(f"google freeBusy refused the calendar: {calendar['errors']}")

    return tuple(
        UtcInterval(
            dt.datetime.fromisoformat(period["start"]).astimezone(dt.UTC),
            dt.datetime.fromisoformat(period["end"]).astimezone(dt.UTC),
        )
        for period in calendar.get("busy", [])
    )


def exchange_code(
    *,
    code: str,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Turn a consent code into a refresh token, or raise.

    **Refuses a response with no refresh token**, which is the failure that
    otherwise ships silently: Google returns 200 with only an access token when
    the grant was not fresh, and storing that gives a connection that works for
    an hour and then stops with no error anybody saw.
    """
    http = client or shared(TIMEOUT)
    try:
        response = http.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise VenueUnavailableError(f"google refused the consent code: {exc}") from exc

    if not isinstance(payload, dict) or not payload.get("refresh_token"):
        raise VenueUnavailableError(
            "Google returned no refresh token — the grant was not fresh, so "
            "access_type=offline and prompt=consent are both required"
        )
    # Checked on what was *granted*, not on what was asked: the request always
    # names `calendar.freebusy`, and whether the mentor ticked it is only
    # knowable from the response.
    require_calendar_scope(payload)
    return payload


def room_name(session_id: str, provider: ConferencingProvider) -> str:
    """A room name that is unique per session and says nothing about anybody.

    **The session id and nothing else.** A name carrying a mentor's handle or a
    mentee's would put both in a URL that ends up in calendar entries, browser
    history and screenshots — and a room name is not access-controlled.
    """
    return f"ef-{provider}-{session_id}"


def rooms_for(settings: Settings) -> RoomsPort:
    """Daily when a key is set, otherwise `NullRooms`. The one place either is
    chosen, for the request path and the job runner alike."""
    key = settings.daily_api_key
    return DailyRooms(key.get_secret_value()) if key else NullRooms()


def calendar_for(settings: Settings) -> CalendarPort:
    """The platform's Google calendar, or `NullCalendar`. The one place either is
    chosen.

    **All three or none.** A refresh token is useless without the client that
    minted it, and two of three configured is the shape most likely to be a
    half-finished setup — failing to `NullCalendar` there is quieter than
    failing every booking with an OAuth error.
    """
    if not (
        settings.google_oauth_client_id
        and settings.google_oauth_client_secret
        and settings.google_calendar_refresh_token
    ):
        return NullCalendar()
    return GoogleCalendar(
        client_id=settings.google_oauth_client_id,
        client_secret=settings.google_oauth_client_secret.get_secret_value(),
        refresh_token=settings.google_calendar_refresh_token.get_secret_value(),
        calendar_id=settings.google_calendar_id,
        reaches=recipient_guard(settings),
    )
