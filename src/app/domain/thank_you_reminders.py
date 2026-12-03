"""Reminding a mentee to record their thank-you (decision 372).

**Emailit sends every reminder; the database never holds the link.** The
invite's token is stored only as its digest, so no email with the upload link
can be built here. The campaign's automation already sends two reminders after
the ask (`AUTO_REMINDER_OFFSETS`); an admin's reminder re-adds `remind_tag` to
the contact, which starts a second automation reading the link the contact
already holds.

**One reminder a day at most** (`REMIND_INTERVAL`), counting the automatic
ones, so a mentee is never asked twice in a day by two admins or by an admin
and the automation.
"""

from __future__ import annotations

import datetime as dt
import enum

from app.domain.enums import ThankYouInviteStatus

__all__ = [
    "AUTO_REMINDER_OFFSETS",
    "MAX_REMIND_BATCH",
    "REMIND_INTERVAL",
    "RemindSkip",
    "last_reminded_at",
    "remind_skip",
    "remind_tag",
]

#: The shortest gap between two reminders to one mentee, of any kind.
REMIND_INTERVAL = dt.timedelta(hours=24)

#: When the campaign's automation reminds a mentee, after the ask: its two
#: waits of three days (Emailit automation "mentee ask and reminders").
AUTO_REMINDER_OFFSETS = (dt.timedelta(days=3), dt.timedelta(days=6))

#: The most invites one remind request may name.
MAX_REMIND_BATCH = 100


class RemindSkip(enum.StrEnum):
    """Why an invite was not reminded."""

    NOT_FOUND = "not_found"
    NOT_INVITED = "not_invited"
    EXPIRED = "expired"
    REMINDED_RECENTLY = "reminded_recently"
    OPTED_OUT = "opted_out"
    SEND_FAILED = "send_failed"


def remind_tag(campaign: str) -> str:
    """The tag whose addition starts the campaign's reminder automation."""
    return f"ty-remind-{campaign}"


def last_reminded_at(
    *,
    reminded_at: dt.datetime | None,
    asked_at: dt.datetime,
    consent_at: dt.datetime | None,
    now: dt.datetime,
) -> dt.datetime | None:
    """The latest reminder already sent: an admin's, or an automatic one.

    ``asked_at`` is when the invite was made, which is when the ask went out
    to within seconds (the trigger tag is added right after the insert). An
    automatic reminder counts once its time has passed, and only before the
    mentee started an upload: the automation stops when their clip arrives.
    """
    sent = [reminded_at] if reminded_at is not None else []
    for offset in AUTO_REMINDER_OFFSETS:
        at = asked_at + offset
        if at <= now and (consent_at is None or at < consent_at):
            sent.append(at)
    return max(sent, default=None)


def remind_skip(
    *,
    status: ThankYouInviteStatus,
    expires_at: dt.datetime,
    last: dt.datetime | None,
    now: dt.datetime,
) -> RemindSkip | None:
    """Why an invite may not be reminded now, or ``None`` if it may."""
    if status != ThankYouInviteStatus.INVITED:
        return RemindSkip.NOT_INVITED
    if expires_at <= now:
        return RemindSkip.EXPIRED
    if last is not None and now - last < REMIND_INTERVAL:
        return RemindSkip.REMINDED_RECENTLY
    return None
