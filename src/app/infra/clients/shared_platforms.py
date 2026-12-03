"""Outside production, a shared platform reaches only listed addresses
(decision 378).

**Emailit is one workspace and Loops one team for staging and production**
(ADR 0025), and staging's accounts came from production exports, so a staging
account can carry a real person's address. Sent anywhere but production, a
call about that address would change the person's contact or email them.

So outside production every call that names an address goes through
`recipient_guard`: an address in ``NONPROD_ALLOWED_RECIPIENTS`` is sent, any
other is **skipped as a no-op, never an error**, and logged once without the
address. Production has no guard. The vendor factories (`audiences_for`,
`live_notifier`, `loops_contacts_for`) apply it, so no caller can forget.

**Not the internal-account rule** (`users.is_internal`): half of it is a live
admin grant, which an address alone cannot tell, and the other half is the demo
domain (``.test``), which no mail server delivers: sending it would bounce on the
shared sending domain and leave junk contacts in production's workspace. A
team member's own address goes in the list.

Google Calendar is not shared, but Google emails every guest, so its factory
applies the guard too: only listed guests are put on an event
(`GoogleCalendar._guests`), and a cancellation emails nobody, since an older
event may still name an unlisted guest. A new integration declares whether it
is shared across environments and whether it reaches a person; if either and
a call names a person, its factory applies this guard.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from app.core.config import Settings
from app.domain.emails import normalise_email

__all__ = ["Reach", "recipient_guard", "withheld"]

logger = logging.getLogger(__name__)

#: Whether a call about this address may leave for a shared platform.
Reach = Callable[[str], bool]


def recipient_guard(settings: Settings) -> Reach | None:
    """``None`` in production; elsewhere, the one test of an address: listed in
    ``NONPROD_ALLOWED_RECIPIENTS``, compared in its stored form, **or a plus
    variant of a listed one** (owner, 2026-12-03): ``local+tag@domain`` passes
    when ``local@domain`` is listed, cut at the first ``+``. An entry with a
    ``+`` matches only itself, an address without exactly one ``@`` never
    matches by the plus rule, and there is no wildcard and no Gmail dot-folding."""
    if settings.environment == "production":
        return None
    listed = frozenset(normalise_email(str(a)) for a in settings.nonprod_allowed_recipients)

    def reaches(address: str) -> bool:
        stored = normalise_email(address)
        if stored in listed:
            return True
        if stored.count("@") != 1:  # not one local part and one domain: fail closed
            return False
        local, domain = stored.split("@")
        return f"{local.split('+', 1)[0]}@{domain}" in listed

    return reaches


def withheld(reaches: Reach | None, address: str, vendor: str, operation: str) -> bool:
    """Whether a call about ``address`` is skipped, leaving the one log line a
    skip leaves (never the address). ``reaches`` is `recipient_guard`'s answer."""
    if reaches is None or reaches(address):
        return False
    logger.info(
        "shared platform call skipped",
        extra={"vendor": vendor, "operation": operation, "reason": "outside_production"},
    )
    return True
