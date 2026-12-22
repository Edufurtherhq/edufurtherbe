"""Mentor profile link tracking: what a visit or a share records (decisions 346-348),
and the days a window of its figures covers (decision 353).

Pure: the client's hints are normalised here, and the visitor key is computed
here, so the rules are tested without a request or a database. The writes are
`infra/db/link_tracking`; the endpoints are `POST /mentors/{handle}/visits`
and `/shares`. The read is `infra/db/link_stats`.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import re
from urllib.parse import urlsplit
from uuid import UUID

from app.domain.activity import ACTIVITY_TZ, activity_day
from app.domain.availability import local_day_start
from app.domain.enums import LinkVia
from app.domain.instants import require_aware
from app.domain.mentor_stats import DaySpan, Window

#: How long a visitor key is: one HMAC-SHA256 digest.
VISITOR_KEY_BYTES = 32
#: How long a day's random key is (decision 348), the HMAC-SHA256 output size.
DAY_KEY_BYTES = 32
#: The longest host name DNS allows; a longer referrer is dropped, not cut.
MAX_REFERRER_HOST = 253
#: How many referrer hosts a window of link figures lists (decision 353).
TOP_REFERRERS = 10


def _first_day_from(instant: dt.datetime) -> dt.date:
    """The first activity day whose midnight is at or after ``instant``."""
    require_aware(instant, "instant must be timezone-aware")
    day = activity_day(instant)
    starts = local_day_start(day, ACTIVITY_TZ)
    return day if starts == instant else day + dt.timedelta(days=1)


def day_span(window: Window) -> DaySpan:
    """The UTC days whose midnight falls in ``window`` (decision 353).

    A link event's day is its `activity_day`, the writer's rule, so this reads
    the days in the same zone (`ACTIVITY_TZ`, UTC) rather than restating it.
    Link events are stored by UTC day, not by instant, so a dashboard window
    `[since, until)` counts the days that **start** inside it: the day under
    way at `until` is in, the part day at `since` is the previous window's. So
    a window of N days covers N days, adjacent windows cover adjacent days, and
    a calendar year covers exactly its own days. Raises `ValueError` on a naive
    edge.
    """
    return DaySpan(_first_day_from(window.since), _first_day_from(window.until))


#: One DNS label: letters, digits and inner hyphens, at most 63 characters.
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
#: A host name with at least one dot (`wa.me`, `l.instagram.com`).
_HOST = re.compile(rf"{_LABEL}(?:\.{_LABEL})+")


def normalise_via(raw: str | None) -> LinkVia | None:
    """The channel a link was shared through, or ``None`` for anything that is
    not one of ours: an unknown value is dropped, never refused, so a link
    edited by hand still counts as a visit."""
    if raw is None:
        return None
    try:
        return LinkVia(raw.strip().lower())
    except ValueError:
        return None


def normalise_referrer_host(raw: str | None) -> str | None:
    """The bare host a visitor came from, or ``None``.

    Lowercased, with any scheme, credentials, path, port, trailing dot and a
    leading ``www.`` taken off. Only a host name survives: an address, a single
    label (`localhost`), anything over `MAX_REFERRER_HOST` characters or
    anything with characters a host cannot carry is ``None``, so the column
    never holds free text a visitor typed.
    """
    if raw is None:
        return None
    value = raw.strip().lower()
    if not value:
        return None
    if "//" not in value:
        value = f"//{value}"
    try:
        host = urlsplit(value).hostname
    except ValueError:
        return None
    if host is None:
        return None
    host = host.rstrip(".")
    host = host.removeprefix("www.")
    if len(host) > MAX_REFERRER_HOST or not _HOST.fullmatch(host):
        return None
    if all(label.isdigit() for label in host.split(".")):
        return None  # an IPv4 address names a machine, not a site
    return host


def member_identity(user_id: UUID) -> str:
    """Who a signed-in visitor is, for `visitor_key`: their user id."""
    return f"user:{user_id}"


def guest_identity(address: str, user_agent: str) -> str:
    """Who a guest is, for `visitor_key`: their address and browser, the
    cookieless pattern's pair. Either may be empty."""
    return f"guest:{address}\n{user_agent}"


def visitor_key(day_key: bytes, mentor_id: UUID, identity: str) -> bytes:
    """The 32-byte key one visitor has for one mentor on one UTC day.

    HMAC-SHA256 under that day's random key (decision 348), over the mentor and
    the identity, so one visitor's keys for two mentors or two days cannot be
    matched. The day's key is deleted once the day is over, after which nobody
    can recompute a stored key from a person.
    """
    message = f"{mentor_id}\n{identity}".encode()
    return hmac.new(day_key, message, hashlib.sha256).digest()
