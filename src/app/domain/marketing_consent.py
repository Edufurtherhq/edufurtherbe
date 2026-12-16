"""What an Emailit webhook delivery means for a member's marketing email (decision 381).

**One unsubscribe stops all marketing.** Emailit's unsubscribe link takes the
contact out of every audience but leaves its workspace-wide marketing status
on, so a series started by a tag could still reach them. Each
``email.unsubscribed`` event therefore turns the marketing status off.
Transactional email (bookings, credits, messages) is never affected.

**Nothing here turns marketing back on.** Emailit fires
``email.resubscribed`` for any resubscribe, including one our own audience
writes cause, and a retried older delivery can land after a newer one, so
acting on it could reverse a person's opt-out. Resubscribes are counted and
logged; turning marketing back on is done by hand, on the person's request.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from app.domain.emails import normalise_email

__all__ = ["RESUBSCRIBED", "UNSUBSCRIBED", "MarketingEvents", "read_marketing_events"]

UNSUBSCRIBED = "email.unsubscribed"
RESUBSCRIBED = "email.resubscribed"


@dataclass(frozen=True, slots=True)
class MarketingEvents:
    """What one delivery holds: who unsubscribed (each once, in order), and
    how many resubscribes and unreadable unsubscribes were left alone."""

    unsubscribed: tuple[str, ...] = ()
    resubscribed: int = 0
    unreadable: int = 0


def read_marketing_events(events: object) -> MarketingEvents:
    """Read a delivery. Never refuses: Emailit retries a refusal, and retrying
    cannot make a body readable, so anything unusable is counted instead."""
    if not isinstance(events, list):
        return MarketingEvents(unreadable=1)
    unsubscribed: dict[str, None] = {}
    resubscribed = unreadable = 0
    for item in events:
        kind = item.get("type") if isinstance(item, Mapping) else None
        if kind == RESUBSCRIBED:
            resubscribed += 1
        elif kind == UNSUBSCRIBED:
            email = _address(item)
            if email is None:
                unreadable += 1
            else:
                unsubscribed[email] = None
    return MarketingEvents(tuple(unsubscribed), resubscribed, unreadable)


def _address(item: Mapping[str, object]) -> str | None:
    """The contact's address, else the single recipient's."""
    data = item.get("data")
    obj = data.get("object") if isinstance(data, Mapping) else None
    if not isinstance(obj, Mapping):
        return None
    contact = obj.get("contact")
    email = contact.get("email") if isinstance(contact, Mapping) else None
    if email is None:
        email = obj.get("to")
    if not isinstance(email, str) or "@" not in email:
        return None
    return normalise_email(email)
