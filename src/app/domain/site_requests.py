"""How a form from the public site reads to the team (PRD 36). Pure."""

from __future__ import annotations

from collections.abc import Mapping

from app.domain.enums import SiteRequestKind

__all__ = ["KEPT_DAYS", "PARTNERSHIP_KINDS", "request_details", "request_title"]

#: The forms the partnerships inbox answers; support answers every other.
PARTNERSHIP_KINDS = frozenset({SiteRequestKind.PARTNER})

#: How long a form is kept before the daily job deletes it. A nomination holds
#: the details of somebody who did not send it, so it goes soonest.
KEPT_DAYS: Mapping[SiteRequestKind, int] = {
    SiteRequestKind.PARTNER: 180,
    SiteRequestKind.NOMINATION: 90,
    SiteRequestKind.PAID_INTEREST: 180,
}

#: Each answer's label, in the order the email lists them. The stored payload
#: is `jsonb`, which keeps no order of its own.
_LABELS = {
    "name": "Name",
    "email": "Email",
    "organization": "Organization",
    "work_email": "Work email",
    "partnership_kind": "Partnership",
    "message": "Message",
    "nominator_name": "Nominated by",
    "nominator_email": "Their email",
    "nominee_name": "Nominee",
    "nominee_email": "Nominee's email",
    "nominee_linkedin": "Nominee's LinkedIn",
    "nominee_school": "Nominee's school",
    "nominee_agreed": "They have agreed",
    "reason": "Reason",
}


def request_title(kind: SiteRequestKind, payload: Mapping[str, object]) -> str:
    """The email's subject: the form, and who sent it."""
    sender = payload.get("name") or payload.get("nominator_name") or ""
    return f"[Site] {kind.value.replace('_', ' ')}: {sender}"


def request_details(payload: Mapping[str, object]) -> str:
    """Every answer given, one a line, under its label."""
    return "\n".join(
        f"{label}: {_shown(payload[key])}"
        for key, label in _LABELS.items()
        if payload.get(key) is not None
    )


def _shown(value: object) -> str:
    if isinstance(value, bool):
        return "Yes" if value else "No"
    return str(value)
