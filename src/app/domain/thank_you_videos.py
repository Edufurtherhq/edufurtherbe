"""Mentees' thank-you videos for their mentors (decision 372).

A mentee is invited by a one-time link to record a short thank-you; the clip is
held by an external video host, reviewed by marketing, and shown to the mentor
from a configured date. The invite's statuses and the hosts a clip can live on
are ``domain.enums.ThankYouInviteStatus`` and ``VideoProvider``, where every vocabulary
is declared; this module holds the rules the invite itself follows.

WHO IS INVITED (`choose_invites`)
=================================
Only pairs with a completed session inside the window are candidates. Each
mentee is assigned to **one** mentor, so nobody is asked twice or credited to
two mentors: most completed sessions in the window, then most all time, then
the mentor they reviewed, then the most recent session (the mentor's id
settles a tie past all four, so a re-run assigns the same way). Each mentor
then keeps their top ``top`` assigned mentees: most sessions in the window,
then the most recent session. Invites from an earlier run of the campaign
hold their mentor's slots and keep their mentee with that mentor. A later
**wave** is such a run with its own trigger tag (`send_tag`): same campaign,
same one invite per mentee.
"""

from __future__ import annotations

import calendar
import datetime as dt
import enum
import hashlib
import re
import secrets
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from urllib.parse import quote, urlsplit
from uuid import UUID

from app.core.config import URL_SAFE_CHARACTERS
from app.domain.availability import utc_midnight
from app.domain.email_values import counted
from app.domain.enums import ThankYouInviteStatus, UploadRefusal
from app.domain.instants import require_aware
from app.domain.messages import app_url

__all__ = [
    "ADMIN_PLAYBACK_LIFETIME",
    "APPROVED_TAG",
    "CLOSED_STATUSES",
    "DEFAULT_CAMPAIGN",
    "DEFAULT_TOP",
    "DEFAULT_WINDOW_MONTHS",
    "LENGTH_SLACK_SECONDS",
    "MAX_CLIP_SECONDS",
    "PASSTHROUGH_PREFIX",
    "RECEIVED_TAG",
    "REVIEWABLE_STATUSES",
    "REVIEW_REASON_MAX_LENGTH",
    "TOKEN_BYTES",
    "TOKEN_HASH_BYTES",
    "UPLOADS_PER_INVITE",
    "UPLOAD_PATH",
    "UPLOAD_WINDOW_KEYS",
    "UPLOAD_WINDOW_SECONDS",
    "WAVE_MAX",
    "WAVE_RULE",
    "ClipAction",
    "PairStats",
    "accepts_upload",
    "approved_tag_removal",
    "assign_mentors",
    "campaign_tag",
    "choose_invites",
    "clip_refusal",
    "end_of_day",
    "invite_passthrough",
    "is_invite_passthrough",
    "keep_top",
    "mentor_tag",
    "new_invite_token",
    "on_clip",
    "passthrough_invite",
    "send_by",
    "send_tag",
    "session_facts",
    "token_digest",
    "too_long",
    "upload_link",
    "upload_origin",
    "wave_name",
    "window_start",
]

#: An invite link's token is stored only as its SHA-256 digest, so a copy of
#: the database opens no links.
TOKEN_HASH_BYTES = 32
#: Bytes of entropy in a link's token (``token_urlsafe`` base64-encodes them).
TOKEN_BYTES = 32
#: The front-end page a mentee records on; the token is its one path segment.
UPLOAD_PATH = "/thank-you/{token}"

DEFAULT_CAMPAIGN = "thank-you-2026"
DEFAULT_WINDOW_MONTHS = 18
DEFAULT_TOP = 5


@dataclass(frozen=True, slots=True)
class PairStats:
    """One mentor and mentee's completed sessions together."""

    mentor_id: UUID
    mentee_id: UUID
    sessions_in_window: int
    sessions_all_time: int
    #: Their minutes together over those all-time sessions, each counted as
    #: `session_stats.counted_minutes` counts it: never unknown, since a
    #: session's booked length is `NOT NULL`.
    minutes_all_time: int
    #: The mentee left a review of this mentor that still stands.
    reviewed: bool
    last_session_at: dt.datetime


def window_start(now: dt.datetime, months: int) -> dt.datetime:
    """``now`` less ``months`` calendar months, the day clamped to the month's
    last (31 August less 6 months is 28 or 29 February)."""
    require_aware(now, "now must be timezone-aware")
    if months < 1:
        raise ValueError("the window is at least one month")
    year, month = divmod(now.year * 12 + now.month - 1 - months, 12)
    month += 1
    day = min(now.day, calendar.monthrange(year, month)[1])
    return now.replace(year=year, month=month, day=day)


def _assignment_rank(pair: PairStats) -> tuple[int, int, bool, float, str]:
    """Smallest first: the mentor a mentee is assigned to."""
    return (
        -pair.sessions_in_window,
        -pair.sessions_all_time,
        not pair.reviewed,
        -pair.last_session_at.timestamp(),
        str(pair.mentor_id),
    )


def _mentor_rank(pair: PairStats) -> tuple[int, float, str]:
    """Smallest first: which of a mentor's assigned mentees they keep."""
    return (-pair.sessions_in_window, -pair.last_session_at.timestamp(), str(pair.mentee_id))


def assign_mentors(pairs: Iterable[PairStats]) -> list[PairStats]:
    """Each mentee with a completed session in the window, with the one mentor
    they are assigned to (the rule is in the module docstring)."""
    by_mentee: dict[UUID, list[PairStats]] = defaultdict(list)
    for pair in pairs:
        if pair.sessions_in_window > 0:
            by_mentee[pair.mentee_id].append(pair)
    return [min(candidates, key=_assignment_rank) for candidates in by_mentee.values()]


def keep_top(
    assigned: Iterable[PairStats],
    *,
    top: int = DEFAULT_TOP,
    taken: Mapping[UUID, int] | None = None,
) -> list[PairStats]:
    """At most ``top`` of each mentor's assigned mentees, less the ``taken``
    slots they already hold; ordered by mentor, then by rank within the mentor."""
    if top < 1:
        raise ValueError("each mentor keeps at least one mentee")
    held = taken or {}
    by_mentor: dict[UUID, list[PairStats]] = defaultdict(list)
    for pair in assigned:
        by_mentor[pair.mentor_id].append(pair)
    return [
        pair
        for mentor_id in sorted(by_mentor, key=str)
        for pair in sorted(by_mentor[mentor_id], key=_mentor_rank)[
            : max(0, top - held.get(mentor_id, 0))
        ]
    ]


def choose_invites(
    pairs: Iterable[PairStats],
    *,
    top: int = DEFAULT_TOP,
    invited: Mapping[UUID, UUID] | None = None,
) -> list[PairStats]:
    """The new invites to create: `assign_mentors`, then `keep_top`.

    ``invited`` is the campaign's invites so far, mentee to mentor. **A mentee
    in it stays with the mentor they were invited for** and is never chosen
    again, and each of those invites holds one of its mentor's ``top`` slots,
    so across runs no mentor has more than ``top`` invites in a campaign.
    """
    already = invited or {}
    fresh = [pair for pair in assign_mentors(pairs) if pair.mentee_id not in already]
    return keep_top(fresh, top=top, taken=Counter(already.values()))


def new_invite_token() -> tuple[str, bytes]:
    """A fresh link token and its digest. The token goes into the link only."""
    token = secrets.token_urlsafe(TOKEN_BYTES)
    return token, _sha256(token)


def upload_link(app_base_url: str, token: str) -> str:
    """The mentee's one-time link to record on."""
    if not app_base_url:
        raise ValueError("an upload link needs the application's origin")
    return app_url(app_base_url, UPLOAD_PATH.format(token=quote(token, safe="")))


def session_facts(sessions: int, minutes: int) -> dict[str, str]:
    """A pair's sessions and minutes for the contact: the numbers, and the same
    ready to print ("1 session", "180 minutes"), since Emailit's templates cannot
    choose a singular. Strings, as every custom field is. Never without minutes:
    a session's booked length is `NOT NULL` (`PairStats.minutes_all_time`)."""
    return {
        "session_count": str(sessions),
        "session_minutes": str(minutes),
        "sessions_text": counted(sessions, "session"),
        "minutes_text": counted(minutes, "minute"),
    }


def end_of_day(day: dt.date) -> dt.datetime:
    """The instant ``day`` ends in UTC: an invite expiring then works all that day."""
    return utc_midnight(day + dt.timedelta(days=1))


def send_by(expires_at: dt.datetime) -> dt.date:
    """The last day an invite expiring at ``expires_at`` takes a clip, in UTC:
    `end_of_day` read backwards."""
    return (expires_at.astimezone(dt.UTC) - dt.timedelta(microseconds=1)).date()


def mentor_tag(slug: str | None, mentor_id: UUID) -> str:
    """The mentor's marketing tag: their handle, or their id without one, so
    two mentors never share a tag the way two first names would."""
    return f"ty-mentor-{slug or mentor_id}"


def campaign_tag(campaign: str) -> str:
    """The campaign's marketing tag."""
    return f"ty-{campaign}"


#: The longest wave name: short lowercase letters and digits keep its trigger tag clean.
WAVE_MAX = 12
#: What a wave's name may be, in words, for every message that states the rule.
WAVE_RULE = f"1-{WAVE_MAX} lowercase letters or digits"
_WAVE = re.compile(f"[a-z0-9]{{1,{WAVE_MAX}}}")


def wave_name(name: str) -> str:
    """``name`` if it may name a wave, else `ValueError`."""
    if not _WAVE.fullmatch(name):
        raise ValueError(f"a wave is {WAVE_RULE}, not {name!r}")
    return name


def send_tag(campaign: str, wave: str | None = None) -> str:
    """**The Emailit automation's trigger**: added last, only once the invite is
    committed and the contact holds its link, so nobody is emailed a dead link.
    The automation starts on this tag, never on the audience add.

    A later ``wave`` of the campaign gets its own tag, ``ty-send-<campaign>-wave-<wave>``,
    so its contacts start a different automation; nothing else about it differs.
    That automation must be live before the wave's ``--apply`` (a contact already
    holding the tag never starts one built later) and keep the ask's reminders at
    3 and 6 days (`thank_you_reminders.AUTO_REMINDER_OFFSETS` assumes them)."""
    tag = f"ty-send-{campaign}"
    return tag if wave is None else f"{tag}-wave-{wave_name(wave)}"


#: The longest clip a mentee is asked for; the recorder stops here.
MAX_CLIP_SECONDS = 90

#: What a link's token may look like: URL-safe base64, as `secrets.token_urlsafe`
#: makes it. Anything else is answered as an unknown link, unread.
_TOKEN = re.compile(f"[{URL_SAFE_CHARACTERS}]{{16,128}}")

#: An invite in one of these is gone as far as its link is concerned: answered
#: exactly as an unknown link is.
CLOSED_STATUSES = frozenset({ThankYouInviteStatus.WITHDRAWN})

#: A clip marketing may watch, approve or reject: received, and not withdrawn.
#: A verdict may be changed, so both verdicts are reviewable again.
REVIEWABLE_STATUSES = frozenset(
    {
        ThankYouInviteStatus.UPLOADED,
        ThankYouInviteStatus.APPROVED,
        ThankYouInviteStatus.REJECTED,
    }
)

#: The longest reason a reviewer may give with a verdict; never shown to the mentee.
REVIEW_REASON_MAX_LENGTH = 1000

#: How long a reviewer's signed playback lasts: a clip is at most
#: `MAX_CLIP_SECONDS` long, and minutes rather than the host's hour keeps a
#: copied link short-lived.
ADMIN_PLAYBACK_LIFETIME = dt.timedelta(minutes=10)


#: Upload URLs one invite may ask for in `UPLOAD_WINDOW_SECONDS`: enough for a
#: mentee who re-records, too few to spend the host's quota.
UPLOADS_PER_INVITE = 5
UPLOAD_WINDOW_SECONDS = 600.0
#: Invites whose recent uploads one process remembers; a campaign has fewer.
UPLOAD_WINDOW_KEYS = 10_000

#: The marketing tag a mentee gets once their clip is received.
RECEIVED_TAG = "video-received"

#: The marketing tag a mentee holds while their clip is approved: the
#: first-five bonus counts it, so a clip that stops being approved loses it.
APPROVED_TAG = "video-approved"


def approved_tag_removal(was: ThankYouInviteStatus, now: ThankYouInviteStatus) -> bool | None:
    """What a status change does to `APPROVED_TAG`: ``False`` adds it,
    ``True`` removes it, ``None`` leaves it alone."""
    approved = ThankYouInviteStatus.APPROVED
    if was == now or approved not in (was, now):
        return None
    return was == approved


def _sha256(token: str) -> bytes:
    """What is stored of a link's token: its SHA-256, `TOKEN_HASH_BYTES` long."""
    return hashlib.sha256(token.encode("ascii")).digest()


def token_digest(token: str) -> bytes | None:
    """The stored digest of a link's token, or ``None`` for one no link could have."""
    if not _TOKEN.fullmatch(token):
        return None
    return _sha256(token)


def accepts_upload(status: ThankYouInviteStatus) -> bool:
    """Only an invite still waiting for its clip takes one; a clip received or
    reviewed is never replaced through the link."""
    return status is ThankYouInviteStatus.INVITED


#: Every asset uploaded through an invite is labelled with this and the invite's
#: id, so a clip is matched to its invite whichever upload it came from, and an
#: asset nobody here labelled (the team's own videos) is never touched.
PASSTHROUGH_PREFIX = "ty-invite:"

#: How far past `MAX_CLIP_SECONDS` a clip may run before it is refused: the
#: recorder stops at the limit, and encoding adds a little.
LENGTH_SLACK_SECONDS = 10


def invite_passthrough(invite_id: UUID) -> str:
    """The label an invite's uploads carry."""
    return f"{PASSTHROUGH_PREFIX}{invite_id}"


def is_invite_passthrough(label: str | None) -> bool:
    """Whether an asset was labelled as an invite's: ours to delete if no
    invite wants it."""
    return label is not None and label.startswith(PASSTHROUGH_PREFIX)


def passthrough_invite(label: str | None) -> UUID | None:
    """The invite an asset's label names, or ``None`` when it names none."""
    if label is None or not is_invite_passthrough(label):
        return None
    try:
        invite_id = UUID(label.removeprefix(PASSTHROUGH_PREFIX))
    except ValueError:
        return None
    return invite_id if invite_passthrough(invite_id) == label else None


def too_long(duration_seconds: float | None) -> bool:
    """A clip longer than asked for, past the slack. Unknown is not too long."""
    return duration_seconds is not None and duration_seconds > (
        MAX_CLIP_SECONDS + LENGTH_SLACK_SECONDS
    )


def clip_refusal(*, errored: bool, duration_seconds: float | None) -> UploadRefusal | None:
    """Why the current upload's clip is refused, or ``None`` to record it: the
    host failed it, or it runs `too_long`."""
    if errored:
        return UploadRefusal.FAILED
    if too_long(duration_seconds):
        return UploadRefusal.TOO_LONG
    return None


def upload_origin(app_base_url: str) -> str:
    """The browser origin uploads come from: ``scheme://host[:port]`` of the
    app's base URL, never its path or a trailing slash."""
    parts = urlsplit(app_base_url)
    return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}"


class ClipAction(enum.StrEnum):
    """What an asset labelled as an invite's does to that invite."""

    #: The clip of the invite's current upload: record it, newest wins.
    RECORD = "record"
    #: The clip already recorded: a redelivery, changes nothing.
    ALREADY_RECORDED = "already_recorded"
    #: Nobody wants it (a superseded upload, a withdrawn or gone invite, a
    #: clip after the recorded one): delete it at the host.
    DELETE = "delete"


def on_clip(
    status: ThankYouInviteStatus | None,
    current_upload_id: str | None,
    recorded_asset_id: str | None,
    upload_id: str | None,
    asset_id: str,
) -> ClipAction:
    """What an asset of ``upload_id`` does to the invite its label names
    (``status`` ``None``: no such invite).

    Only an ``invited`` invite's current upload is recorded, so a retake's
    earlier upload never becomes the clip; the asset it noted is that upload's
    even when an event names no upload. The clip already recorded is a
    redelivery; every other asset is deleted, so none is left at the host
    outside the purge.
    """
    current = upload_id is not None and upload_id == current_upload_id
    noted = recorded_asset_id == asset_id
    if status is ThankYouInviteStatus.INVITED and (current or noted):
        return ClipAction.RECORD
    if status is not None and status not in CLOSED_STATUSES and noted:
        return ClipAction.ALREADY_RECORDED
    return ClipAction.DELETE
