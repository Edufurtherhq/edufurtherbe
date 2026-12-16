"""What an Emailit unsubscribe means for a member's marketing email (decision 381).

**One unsubscribe stops all marketing.** Emailit's unsubscribe link takes the
contact out of every audience but leaves its workspace-wide marketing status
on, so a series started by a tag could still reach them. Each
``email.unsubscribed`` event therefore turns the marketing status off, and an
``email.resubscribed`` turns it back on. Transactional email (bookings,
credits, messages) is never affected: Emailit does not apply marketing status
to it.

A delivery is a list of events, oldest first; per person the last one wins.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from app.domain.emails import normalise_email

__all__ = ["MARKETING_EVENTS", "MarketingChoice", "marketing_choices"]

#: The events that carry a marketing choice, and whether each subscribes.
MARKETING_EVENTS: Mapping[str, bool] = {
    "email.unsubscribed": False,
    "email.resubscribed": True,
}


@dataclass(frozen=True, slots=True)
class MarketingChoice:
    """A person's marketing email, on or off."""

    email: str
    subscribed: bool


def marketing_choices(events: object) -> list[MarketingChoice]:
    """The final choice per person in a delivery. Anything that is not a
    marketing event with a contact address is ignored, never refused: Emailit
    retries a refusal, and retrying cannot make it readable."""
    found: dict[str, bool] = {}
    for item in events if isinstance(events, list) else ():
        email, subscribed = _choice(item)
        if email is not None and subscribed is not None:
            found[email] = subscribed  # a later event overwrites: the latest wins
    return [MarketingChoice(email, subscribed) for email, subscribed in found.items()]


def _choice(item: object) -> tuple[str | None, bool | None]:
    if not isinstance(item, Mapping):
        return None, None
    subscribed = MARKETING_EVENTS.get(item.get("type"))  # type: ignore[arg-type]
    data = item.get("data")
    obj = data.get("object") if isinstance(data, Mapping) else None
    contact = obj.get("contact") if isinstance(obj, Mapping) else None
    email = contact.get("email") if isinstance(contact, Mapping) else None
    if not isinstance(email, str) or "@" not in email:
        return None, None
    return normalise_email(email), subscribed
