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
hold their mentor's slots and keep their mentee with that mentor.
"""

from __future__ import annotations

import calendar
import datetime as dt
import hashlib
import secrets
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from urllib.parse import quote
from uuid import UUID

from app.domain.messages import app_url

__all__ = [
    "DEFAULT_CAMPAIGN",
    "DEFAULT_EXPIRES_ON",
    "DEFAULT_TOP",
    "DEFAULT_WINDOW_MONTHS",
    "TOKEN_BYTES",
    "TOKEN_HASH_BYTES",
    "UPLOAD_PATH",
    "PairStats",
    "assign_mentors",
    "campaign_tag",
    "choose_invites",
    "end_of_day",
    "keep_top",
    "mentor_tag",
    "new_invite_token",
    "send_tag",
    "token_digest",
    "upload_link",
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
#: The 2026 links work through the last day of January 2027, UTC.
DEFAULT_EXPIRES_ON = dt.date(2027, 1, 31)


@dataclass(frozen=True, slots=True)
class PairStats:
    """One mentor and mentee's completed sessions together."""

    mentor_id: UUID
    mentee_id: UUID
    sessions_in_window: int
    sessions_all_time: int
    #: The mentee left a review of this mentor that still stands.
    reviewed: bool
    last_session_at: dt.datetime


def window_start(now: dt.datetime, months: int) -> dt.datetime:
    """``now`` less ``months`` calendar months, the day clamped to the month's
    last (31 August less 6 months is 28 or 29 February)."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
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


def token_digest(token: str) -> bytes:
    """What is stored of a link's token: its SHA-256, `TOKEN_HASH_BYTES` long."""
    return hashlib.sha256(token.encode("ascii")).digest()


def new_invite_token() -> tuple[str, bytes]:
    """A fresh link token and its digest. The token goes into the link only."""
    token = secrets.token_urlsafe(TOKEN_BYTES)
    return token, token_digest(token)


def upload_link(app_base_url: str, token: str) -> str:
    """The mentee's one-time link to record on."""
    if not app_base_url:
        raise ValueError("an upload link needs the application's origin")
    return app_url(app_base_url, UPLOAD_PATH.format(token=quote(token, safe="")))


def end_of_day(day: dt.date) -> dt.datetime:
    """The instant ``day`` ends in UTC: an invite expiring then works all that day."""
    return dt.datetime.combine(day + dt.timedelta(days=1), dt.time(), tzinfo=dt.UTC)


def mentor_tag(slug: str | None, mentor_id: UUID) -> str:
    """The mentor's marketing tag: their handle, or their id without one, so
    two mentors never share a tag the way two first names would."""
    return f"ty-mentor-{slug or mentor_id}"


def campaign_tag(campaign: str) -> str:
    """The campaign's marketing tag."""
    return f"ty-{campaign}"


def send_tag(campaign: str) -> str:
    """**The Emailit automation's trigger**: added last, only once the invite is
    committed and the contact holds its link, so nobody is emailed a dead link.
    The automation starts on this tag, never on the audience add."""
    return f"ty-send-{campaign}"
