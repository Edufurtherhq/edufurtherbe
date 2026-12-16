"""What an Emailit webhook delivery means for a member's marketing email
(decisions 381 and 382).

**One unsubscribe stops all marketing** (381). Emailit's unsubscribe link takes
the contact out of every audience but leaves its workspace-wide marketing
status on, so a series started by a tag could still reach them. Each
``email.unsubscribed`` event therefore turns the marketing status off.
Transactional email (bookings, credits, messages) is never affected.

**A resubscribe turns it back on, if it is the latest choice** (382). Emailit
fires ``email.resubscribed`` only when the person resubscribes on its page; an
audience re-add our own sync makes fires a different event (measured on
staging, 2026-12-16). Retries can deliver an older event after a newer one, so
every choice carries the time Emailit gives it, and only a choice later than
the last one recorded for that address is applied. A resubscribe with no
readable time is never applied; an unsubscribe with none is taken as made when
it arrives, since stopping is always the safe side.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass

from app.domain.emails import normalise_email
from app.domain.enums import MarketingChoice

__all__ = [
    "RESUBSCRIBED",
    "UNSUBSCRIBED",
    "Choice",
    "MarketingEvents",
    "address_hash",
    "read_marketing_events",
]

UNSUBSCRIBED = "email.unsubscribed"
RESUBSCRIBED = "email.resubscribed"

#: The event type, its choice, and the field holding the time it was made.
_KINDS: dict[str, tuple[MarketingChoice, str]] = {
    UNSUBSCRIBED: (MarketingChoice.UNSUBSCRIBED, "unsubscribed_at"),
    RESUBSCRIBED: (MarketingChoice.RESUBSCRIBED, "resubscribed_at"),
}


@dataclass(frozen=True, slots=True)
class Choice:
    """One person's choice: who, which, and when Emailit says it was made
    (``None`` when the event carries no readable time)."""

    email: str
    choice: MarketingChoice
    at: dt.datetime | None


@dataclass(frozen=True, slots=True)
class MarketingEvents:
    """What one delivery holds: the choices in delivery order, each repeat
    dropped, and how many choice events had no readable address."""

    choices: tuple[Choice, ...] = ()
    unreadable: int = 0


def read_marketing_events(events: object) -> MarketingEvents:
    """Read a delivery. Never refuses: Emailit retries a refusal, and retrying
    cannot make a body readable, so anything unusable is counted instead."""
    if not isinstance(events, list):
        return MarketingEvents(unreadable=1)
    choices: dict[Choice, None] = {}
    unreadable = 0
    for item in events:
        kind = item.get("type") if isinstance(item, Mapping) else None
        if not isinstance(kind, str) or kind not in _KINDS:
            continue
        choice, time_field = _KINDS[kind]
        obj = _object(item)
        email = _address(obj)
        if email is None:
            unreadable += 1
            continue
        choices[Choice(email, choice, _time(obj, time_field))] = None
    return MarketingEvents(tuple(choices), unreadable)


def address_hash(email: str) -> bytes:
    """The SHA-256 of the normalised address: the only form a choice is
    stored in, so the table holds no address."""
    return hashlib.sha256(normalise_email(email).encode("utf-8")).digest()


def _object(item: Mapping[str, object]) -> Mapping[str, object] | None:
    data = item.get("data")
    obj = data.get("object") if isinstance(data, Mapping) else None
    return obj if isinstance(obj, Mapping) else None


def _address(obj: Mapping[str, object] | None) -> str | None:
    """The contact's address, else the single recipient's."""
    if obj is None:
        return None
    contact = obj.get("contact")
    email = contact.get("email") if isinstance(contact, Mapping) else None
    if email is None:
        email = obj.get("to")
    if not isinstance(email, str) or "@" not in email:
        return None
    return normalise_email(email)


def _time(obj: Mapping[str, object] | None, field: str) -> dt.datetime | None:
    """The choice's time, timezone-aware, or ``None`` if absent or unreadable.
    A time with no zone is not guessed at: it is unreadable."""
    raw = obj.get(field) if obj is not None else None
    if not isinstance(raw, str):
        return None
    try:
        at = dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    return at if at.tzinfo is not None else None
