"""Emailit contacts, audiences and tags, for marketing campaigns (ADR 0025,
2026-12-02 amendment: Emailit carries marketing and non-core service mail).

**Nobody who opted out is ever resubscribed.** Two Emailit behaviours make that
something this adapter has to do rather than something it gets for free:

- Adding a subscriber *resubscribes* an unsubscribed one, answering ``200``
  rather than ``201`` (Add a subscriber). So before adding, the contact's
  workspace-wide ``unsubscribed`` and the audience's own ``subscribed`` are
  read, and either opt-out skips the add. A ``200`` on the add can then only be
  an opt-out made after the check, and it is put straight back.
- Every contact or subscriber body may carry ``unsubscribed``, ``subscribed``
  or ``audiences``. None is ever sent, except ``subscribed: false`` to restore
  an opt-out.

Emailit stores email in lower case and accepts it, URL-encoded, wherever an id
goes, so the address is the handle and no Emailit id is kept.
"""

from __future__ import annotations

import enum
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import quote

import httpx

from app.core.config import EMAILIT_API, Settings
from app.core.errors import UpstreamError
from app.infra.http.client import shared

__all__ = [
    "AudienceContact",
    "AudienceOutcome",
    "AudiencesPort",
    "EmailitAudiences",
    "EmailitError",
    "NullAudiences",
    "audiences_for",
]

logger = logging.getLogger(__name__)

TIMEOUT = httpx.Timeout(15.0)


class EmailitError(UpstreamError):
    """Emailit refused, or was unreachable. Names the status or the error's type
    only: never the address, the body or the key."""


class AudienceOutcome(enum.StrEnum):
    """What adding a contact to an audience did."""

    ADDED = "added"
    ALREADY_SUBSCRIBED = "already_subscribed"
    #: The contact opted out, of all marketing or of this audience.
    SKIPPED_UNSUBSCRIBED = "skipped_unsubscribed"
    #: No Emailit key: nothing was sent.
    NOT_CONFIGURED = "not_configured"


@dataclass(frozen=True, slots=True)
class AudienceContact:
    """A contact as a campaign writes it. Custom fields are keyed by Emailit's
    custom field key (e.g. ``mentor_first_name``, ``upload_link``, ``campaign``)."""

    email: str
    first_name: str | None = None
    last_name: str | None = None
    custom_fields: Mapping[str, str] = field(default_factory=dict)


class AudiencesPort(Protocol):
    """What a campaign needs of the marketing provider. `EmailitAudiences` and
    `NullAudiences` both satisfy it, and mypy holds them to it through
    `audiences_for`."""

    def upsert_contact(self, contact: AudienceContact) -> None: ...

    def add_to_audience(self, email: str, audience_id: str) -> AudienceOutcome: ...

    def add_tags(self, email: str, tags: Sequence[str]) -> None: ...


def normalised(email: str) -> str:
    """The same address in any case is the same contact."""
    return email.strip().lower()


class NullAudiences:
    """Sends nothing. The default, with no key configured."""

    def upsert_contact(self, contact: AudienceContact) -> None:
        del contact

    def add_to_audience(self, email: str, audience_id: str) -> AudienceOutcome:
        del email, audience_id
        return AudienceOutcome.NOT_CONFIGURED

    def add_tags(self, email: str, tags: Sequence[str]) -> None:
        del email, tags


class EmailitAudiences:
    """Emailit's v2 API. The key travels on each request, never on the shared
    client (#370)."""

    def __init__(self, api_key: str, base: str, client: httpx.Client | None = None) -> None:
        self._client = client or shared(TIMEOUT)
        self._auth = {"Authorization": f"Bearer {api_key}"}
        self.base = base.rstrip("/")

    def __repr__(self) -> str:
        return f"EmailitAudiences(base={self.base!r})"

    def upsert_contact(self, contact: AudienceContact) -> None:
        """Create the contact, or update the one with this address.

        **Update replaces every custom field**, so the existing contact's are
        carried and ours win on a shared key. Names and custom fields only:
        status and memberships are left as they are."""
        email = normalised(contact.email)
        fields: dict[str, Any] = {"custom_fields": dict(contact.custom_fields)}
        if contact.first_name is not None:
            fields["first_name"] = contact.first_name
        if contact.last_name is not None:
            fields["last_name"] = contact.last_name
        created = self._send("POST", "/contacts", {"email": email, **fields}, allow=(409,))
        if created.status_code != httpx.codes.CONFLICT:
            return
        existing = _json(created).get("existing")
        if not isinstance(existing, dict):
            existing = _json(self._send("GET", _contact(email)))
        kept = existing.get("custom_fields")
        fields["custom_fields"] = {
            **(kept if isinstance(kept, dict) else {}),
            **fields["custom_fields"],
        }
        self._send("POST", _contact(email), fields)

    def add_to_audience(self, email: str, audience_id: str) -> AudienceOutcome:
        """Subscribe the contact to the audience, unless they opted out."""
        email = normalised(email)
        found = self._send("GET", _contact(email), allow=(404,))
        if found.status_code == httpx.codes.OK and _json(found).get("unsubscribed") is True:
            return AudienceOutcome.SKIPPED_UNSUBSCRIBED
        member = self._send("GET", _subscriber(audience_id, email), allow=(404,))
        if member.status_code == httpx.codes.OK:
            if _json(member).get("subscribed") is True:
                return AudienceOutcome.ALREADY_SUBSCRIBED
            return AudienceOutcome.SKIPPED_UNSUBSCRIBED
        # The address alone: names or fields here overwrite the contact's.
        added = self._send(
            "POST",
            f"/audiences/{_segment(audience_id)}/subscribers",
            {"email": email},
            allow=(409,),
        )
        if added.status_code == httpx.codes.CONFLICT:
            return AudienceOutcome.ALREADY_SUBSCRIBED
        if added.status_code == httpx.codes.OK:
            # 200 is "an unsubscribed contact was subscribed again": an opt-out
            # made since the check above. Restore it.
            logger.warning("emailit resubscribed an opted-out subscriber; restoring the opt-out")
            self._send("POST", _subscriber(audience_id, email), {"subscribed": False})
            return AudienceOutcome.SKIPPED_UNSUBSCRIBED
        return AudienceOutcome.ADDED

    def add_tags(self, email: str, tags: Sequence[str]) -> None:
        """Add tags, keeping the contact's others. Emailit lower-cases them."""
        self._send("POST", f"{_contact(normalised(email))}/tags", {"tags": list(tags)})

    def _send(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        allow: tuple[int, ...] = (),
    ) -> httpx.Response:
        """One request; a status of 400 or above not in `allow` raises."""
        try:
            response = self._client.request(
                method, f"{self.base}{path}", headers=self._auth, json=payload
            )
        except httpx.HTTPError as exc:
            raise EmailitError(f"emailit {method} failed: {type(exc).__name__}") from None
        if response.status_code >= httpx.codes.BAD_REQUEST and response.status_code not in allow:
            raise EmailitError(f"emailit {method} failed with {response.status_code}")
        return response


def _segment(value: str) -> str:
    return quote(value, safe="")


def _contact(email: str) -> str:
    return f"/contacts/{_segment(email)}"


def _subscriber(audience_id: str, email: str) -> str:
    return f"/audiences/{_segment(audience_id)}/subscribers/{_segment(email)}"


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        parsed = response.json()
    except ValueError:
        raise EmailitError(f"emailit answered {response.status_code} without JSON") from None
    if not isinstance(parsed, dict):
        raise EmailitError(f"emailit answered {response.status_code} with an unexpected shape")
    return parsed


def audiences_for(settings: Settings) -> AudiencesPort:
    """Emailit when a key is set, otherwise `NullAudiences`. The one place
    either is chosen."""
    key = settings.emailit_api_key
    if key is None or not key.get_secret_value().strip():
        return NullAudiences()
    return EmailitAudiences(key.get_secret_value(), settings.emailit_api_base or EMAILIT_API)
