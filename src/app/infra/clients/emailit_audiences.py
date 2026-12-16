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

`delete_contact` is account purge's, beside `LoopsContacts.delete`, so a purged
account leaves nothing at Emailit either.

**Leaving an audience keeps an opt-out.** `remove_from_audience` deletes only a
subscribed membership: deleting an unsubscribed one would erase the only record
that the person opted out of that audience (Remove a subscriber). A campaign's
unsubscribe link turns off every audience the contact is on but not the
contact's own flag (Unsubscribes), so `standing` lets a caller see an
opt-out in another audience before adding, by `_standing`, the one opt-out
rule `add_to_audience` and `retag` use too.
"""

from __future__ import annotations

import enum
import logging
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import quote

import httpx

from app.core.config import Settings
from app.domain.emails import normalise_email
from app.domain.member_sync import ROLE_FIELD, ObservedContact, ObservedSubscriber
from app.infra.clients.emailit import EmailitApi, EmailitError, emailit_api
from app.infra.clients.shared_platforms import Reach, recipient_guard, withheld
from app.infra.http.retry import backoff_for, doubling_backoff

__all__ = [
    "AudienceContact",
    "AudienceOutcome",
    "AudiencesPort",
    "EmailitAudiences",
    "EmailitError",
    "GuardedAudiences",
    "NullAudiences",
    "OptOutRestoreFailedError",
    "TriggerUnknownError",
    "audiences_for",
    "sending",
]

logger = logging.getLogger(__name__)

#: Subscribers per page when listing an audience: Emailit's maximum.
PAGE_SIZE = 100
#: Pages read from one audience before giving up: a guard against a pager that
#: never ends, far above any audience this platform has (100,000 members).
MAX_PAGES = 1000

#: Tries at putting back an opt-out Emailit undid. Setting ``subscribed: false``
#: is idempotent, so unlike `send_with_backoff` a 5xx or a timeout is retried too.
RESTORE_ATTEMPTS = 3


class TriggerUnknownError(Exception):
    """A tag that starts an automation failed: whether Emailit applied it is
    unknown. Not an `UpstreamError`, so a caller's "nothing was sent" handling
    can never catch it."""


class OptOutRestoreFailedError(EmailitError):
    """Emailit resubscribed someone who had opted out, and putting the opt-out
    back failed every time. A person has to restore it by hand."""


class AudienceOutcome(enum.StrEnum):
    """What adding a contact to an audience did."""

    ADDED = "added"
    #: `untag_contact`: the tags were removed (one the contact lacked is ignored).
    REMOVED = "removed"
    ALREADY_SUBSCRIBED = "already_subscribed"
    #: The contact opted out, of all marketing or of this audience.
    SKIPPED_UNSUBSCRIBED = "skipped_unsubscribed"
    #: No Emailit key: nothing was sent.
    NOT_CONFIGURED = "not_configured"
    #: `retag`, `tag_contact` and `untag_contact`: no contact for the address
    #: (`retag`: or not in the audience).
    NO_CONTACT = "no_contact"
    #: Outside production, an address not listed: nothing was sent (decision 378).
    SKIPPED_OUTSIDE_PRODUCTION = "skipped_outside_production"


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

    #: Whether a provider is behind it: ``False`` sends nothing.
    configured: bool

    def upsert_contact(self, contact: AudienceContact) -> None: ...

    def add_to_audience(self, email: str, audience_id: str) -> AudienceOutcome: ...

    def add_tags(self, email: str, tags: Sequence[str]) -> None: ...

    def tag_contact(self, email: str, tags: Sequence[str]) -> AudienceOutcome: ...

    def untag_contact(self, email: str, tags: Sequence[str]) -> AudienceOutcome: ...

    def retag(self, email: str, tag: str, audience_id: str) -> AudienceOutcome: ...

    def remove_tags(self, email: str, tags: Sequence[str]) -> None: ...

    def remove_from_audience(self, email: str, audience_id: str) -> bool: ...

    def standing(self, email: str, audience_id: str) -> AudienceOutcome | None: ...

    def subscribers(self, audience_id: str) -> Iterator[tuple[str, ObservedSubscriber]]: ...

    def listed_contacts(self) -> Iterator[tuple[str, ObservedContact]]: ...

    def delete_contact(self, email: str) -> None: ...

    def stop_marketing(self, email: str) -> bool: ...

    def resume_marketing(self, email: str) -> bool: ...


class NullAudiences:
    """Sends nothing. The default, with no key configured."""

    configured = False

    def upsert_contact(self, contact: AudienceContact) -> None:
        del contact

    def add_to_audience(self, email: str, audience_id: str) -> AudienceOutcome:
        del email, audience_id
        return AudienceOutcome.NOT_CONFIGURED

    def add_tags(self, email: str, tags: Sequence[str]) -> None:
        del email, tags

    def tag_contact(self, email: str, tags: Sequence[str]) -> AudienceOutcome:
        del email, tags
        return AudienceOutcome.NOT_CONFIGURED

    def untag_contact(self, email: str, tags: Sequence[str]) -> AudienceOutcome:
        del email, tags
        return AudienceOutcome.NOT_CONFIGURED

    def retag(self, email: str, tag: str, audience_id: str) -> AudienceOutcome:
        del email, tag, audience_id
        return AudienceOutcome.NOT_CONFIGURED

    def remove_tags(self, email: str, tags: Sequence[str]) -> None:
        del email, tags

    def remove_from_audience(self, email: str, audience_id: str) -> bool:
        del email, audience_id
        return False

    def standing(self, email: str, audience_id: str) -> AudienceOutcome | None:
        del email, audience_id
        return None

    def subscribers(self, audience_id: str) -> Iterator[tuple[str, ObservedSubscriber]]:
        del audience_id
        return iter(())

    def listed_contacts(self) -> Iterator[tuple[str, ObservedContact]]:
        return iter(())

    def delete_contact(self, email: str) -> None:
        del email

    def stop_marketing(self, email: str) -> bool:
        del email
        return False

    def resume_marketing(self, email: str) -> bool:
        del email
        return False


class EmailitAudiences:
    """Emailit's v2 API, through `EmailitApi`."""

    configured = True

    def __init__(self, api: EmailitApi, *, sleep: Callable[[float], None] = time.sleep) -> None:
        self._api = api
        self.base = api.base
        # Injected so a retry test asserts the backoff without spending it.
        self._sleep = sleep

    def __repr__(self) -> str:
        return f"EmailitAudiences(base={self.base!r})"

    def upsert_contact(self, contact: AudienceContact) -> None:
        """Create the contact, or update the one with this address.

        **Update replaces every custom field**, so the existing contact's are
        carried and ours win on a shared key. Names and custom fields only:
        status and memberships are left as they are."""
        email = normalise_email(contact.email)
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
        email = normalise_email(email)
        found = self._send("GET", _contact(email), allow=(404,))
        standing = self._standing(found, email, audience_id)
        if standing is not None:
            return standing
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
            logger.warning(
                "emailit resubscribed an opted-out subscriber; restoring the opt-out",
                extra={"audience_id": audience_id},
            )
            self._restore_opt_out(audience_id, email)
            return AudienceOutcome.SKIPPED_UNSUBSCRIBED
        return AudienceOutcome.ADDED

    def add_tags(self, email: str, tags: Sequence[str]) -> None:
        """Add tags, keeping the contact's others. Emailit lower-cases them."""
        self._send("POST", f"{_contact(normalise_email(email))}/tags", {"tags": list(tags)})

    def tag_contact(self, email: str, tags: Sequence[str]) -> AudienceOutcome:
        """Add tags to the contact Emailit holds for the address: `ADDED`, or
        `NO_CONTACT` with nothing sent, which no retry changes (decision 372).
        Any refusal raises `EmailitError`."""
        email = normalise_email(email)
        if self._held(email) is None:
            return AudienceOutcome.NO_CONTACT
        self.add_tags(email, tags)
        return AudienceOutcome.ADDED

    def untag_contact(self, email: str, tags: Sequence[str]) -> AudienceOutcome:
        """`tag_contact`'s reverse: `REMOVED`, or `NO_CONTACT` with nothing
        sent, by the same rule (`_held`). Any refusal raises `EmailitError`."""
        email = normalise_email(email)
        if self._held(email) is None:
            return AudienceOutcome.NO_CONTACT
        self.remove_tags(email, tags)
        return AudienceOutcome.REMOVED

    def _held(self, email: str) -> httpx.Response | None:
        """The contact Emailit holds for ``email``, or ``None``: the one rule
        for no contact (`NO_CONTACT`), for `retag`, `tag_contact` and `untag_contact`."""
        found = self._send("GET", _contact(email), allow=(404,))
        return None if found.status_code == httpx.codes.NOT_FOUND else found

    def retag(self, email: str, tag: str, audience_id: str) -> AudienceOutcome:
        """Remove ``tag`` and add it again, so a "tag added" automation starts
        once more: re-adding a tag the contact holds starts nothing.

        Read first, and touched only as a current subscriber of ``audience_id``:
        an opt-out, of all marketing or of the audience, is skipped
        (`_standing`, the same check as `add_to_audience`); no contact for the
        address, or none in the audience, is `NO_CONTACT`, since the automation
        would have no link (a mentee who changed their address since the ask is
        one). The final add failing raises `TriggerUnknownError`: Emailit may
        have applied it. Any earlier failure raises `EmailitError`: nothing
        started."""
        email = normalise_email(email)
        found = self._held(email)
        if found is None:
            return AudienceOutcome.NO_CONTACT
        standing = self._standing(found, email, audience_id)
        if standing is None:
            return AudienceOutcome.NO_CONTACT
        if standing is not AudienceOutcome.ALREADY_SUBSCRIBED:
            return standing
        tags = f"{_contact(email)}/tags"
        self._send("DELETE", tags, {"tags": [tag]}, allow=(404,))
        try:
            self._send("POST", tags, {"tags": [tag]})
        except EmailitError as exc:
            raise TriggerUnknownError(type(exc).__name__) from exc
        return AudienceOutcome.ADDED

    def _standing(
        self, found: httpx.Response, email: str, audience_id: str
    ) -> AudienceOutcome | None:
        """Where the contact ``found`` stands with the audience: opted out of
        all marketing or of the audience (`SKIPPED_UNSUBSCRIBED`), subscribed
        (`ALREADY_SUBSCRIBED`), or ``None`` when not in it. The one opt-out
        check, for adding, for retagging and for a member's move (`standing`)."""
        if found.status_code == httpx.codes.OK and _json(found).get("unsubscribed") is True:
            return AudienceOutcome.SKIPPED_UNSUBSCRIBED
        subscribed = self._membership(email, audience_id)
        if subscribed is None:
            return None
        if subscribed:
            return AudienceOutcome.ALREADY_SUBSCRIBED
        return AudienceOutcome.SKIPPED_UNSUBSCRIBED

    def standing(self, email: str, audience_id: str) -> AudienceOutcome | None:
        """`_standing` for a caller that has not read the contact: whether
        adding them to ``audience_id`` would meet an opt-out."""
        email = normalise_email(email)
        return self._standing(self._send("GET", _contact(email), allow=(404,)), email, audience_id)

    def _membership(self, email: str, audience_id: str) -> bool | None:
        """The audience's record of the contact: subscribed, ``False`` for an
        opt-out kept there, ``None`` for none. Read, never judged: whether
        that is an opt-out is `_standing`'s call."""
        member = self._send("GET", _subscriber(audience_id, email), allow=(404,))
        if member.status_code != httpx.codes.OK:
            return None
        return _json(member).get("subscribed") is True

    def remove_tags(self, email: str, tags: Sequence[str]) -> None:
        """Remove tags; one the contact does not have is ignored by Emailit."""
        self._send("DELETE", f"{_contact(normalise_email(email))}/tags", {"tags": list(tags)})

    def remove_from_audience(self, email: str, audience_id: str) -> bool:
        """Take a **subscribed** contact out of the audience; whether it was.

        Not a member, or unsubscribed, is left alone: the unsubscribed record is
        the opt-out, and deleting it would let a later add subscribe them."""
        email = normalise_email(email)
        if self._membership(email, audience_id) is not True:
            return False
        self._send("DELETE", _subscriber(audience_id, email), allow=(404,))
        return True

    def subscribers(self, audience_id: str) -> Iterator[tuple[str, ObservedSubscriber]]:
        """Every membership of the audience, subscribed or not, by address."""
        for email, item in self._listed(f"/audiences/{_segment(audience_id)}/subscribers"):
            yield email, _observed(audience_id, item)

    def listed_contacts(self) -> Iterator[tuple[str, ObservedContact]]:
        """Every contact's role and tags, by address. **The subscriber list
        sends its custom fields empty** though the contact holds them
        (production, 2026-12-16), so both are read here, never from
        `subscribers`. Tags come as a list of names (production, 100 of
        100 contacts, 2026-12-16)."""
        for email, item in self._listed("/contacts"):
            yield email, ObservedContact(role=_role(item), tags=_tags(item))

    def _listed(self, path: str) -> Iterator[tuple[str, Mapping[str, Any]]]:
        """Every item of a paged list, by address, until no next page."""
        for page in range(1, MAX_PAGES + 1):
            found = _json(self._send("GET", f"{path}?page={page}&limit={PAGE_SIZE}"))
            data = found.get("data")
            for item in data if isinstance(data, list) else ():
                if isinstance(item, dict) and isinstance(item.get("email"), str):
                    yield normalise_email(item["email"]), item
            if not found.get("next_page_url"):
                return
        raise EmailitError(f"emailit {path} has more than {MAX_PAGES} pages")

    def delete_contact(self, email: str) -> None:
        """Delete the contact and its audience memberships. **None to delete is
        done**, so a purge retried after a partial run finishes."""
        self._send("DELETE", _contact(normalise_email(email)), allow=(404,))

    def stop_marketing(self, email: str) -> bool:
        """Turn the contact's workspace-wide marketing status off (decision
        381): every campaign and marketing automation email stops, never a
        transactional one. See `_set_marketing`."""
        return self._set_marketing(email, unsubscribed=True)

    def resume_marketing(self, email: str) -> bool:
        """Turn it back on, for a resubscribe the person made themselves
        (decision 382). See `_set_marketing`."""
        return self._set_marketing(email, unsubscribed=False)

    def _set_marketing(self, email: str, *, unsubscribed: bool) -> bool:
        """Set the marketing status; doing it twice is the same as once.
        ``False`` when Emailit holds no contact for the address or refuses
        this one address for good (logged, never raised, so one address
        cannot hold back the rest of a delivery); a failure that may pass
        raises."""
        found = self._send(
            "POST",
            _contact(normalise_email(email)),
            {"unsubscribed": unsubscribed},
            allow=_FINAL_REFUSALS,
        )
        if found.status_code in _FINAL_REFUSALS[1:]:
            logger.warning(
                "emailit refused a marketing status change",
                extra={"status": found.status_code, "unsubscribed": unsubscribed},
            )
        return found.status_code < httpx.codes.BAD_REQUEST

    def _restore_opt_out(self, audience_id: str, email: str) -> None:
        """Set ``subscribed: false`` again, up to `RESTORE_ATTEMPTS` times."""
        for attempt in range(1, RESTORE_ATTEMPTS + 1):
            try:
                response = self._api.raw(
                    "POST", _subscriber(audience_id, email), {"subscribed": False}
                )
            except httpx.HTTPError as exc:
                error, pause = type(exc).__name__, doubling_backoff(attempt)
            else:
                if response.status_code < httpx.codes.BAD_REQUEST:
                    return
                error, pause = str(response.status_code), backoff_for(response, attempt)
            logger.warning(
                "emailit opt-out restore failed",
                extra={"audience_id": audience_id, "attempt": attempt, "error": error},
            )
            if attempt < RESTORE_ATTEMPTS:
                self._sleep(pause)
        logger.error("emailit opt-out not restored", extra={"audience_id": audience_id})
        raise OptOutRestoreFailedError(
            f"emailit resubscribed an opted-out contact in audience {audience_id} and "
            f"restoring the opt-out failed {RESTORE_ATTEMPTS} times: restore it by hand"
        )

    def _send(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        allow: tuple[int, ...] = (),
    ) -> httpx.Response:
        """One request; a status of 400 or above not in `allow` raises."""
        return self._api.send(method, path, payload, allow=allow)


#: Answers about one address that retrying cannot change: no such contact
#: first, then a request Emailit refuses for that address. A 401, 403 or 429
#: is about our key or our rate, so it raises and the delivery is retried.
_FINAL_REFUSALS = (404, 400, 409, 422)


def _segment(value: str) -> str:
    return quote(value, safe="")


def _contact(email: str) -> str:
    return f"/contacts/{_segment(email)}"


def _subscriber(audience_id: str, email: str) -> str:
    return f"/audiences/{_segment(audience_id)}/subscribers/{_segment(email)}"


_json = EmailitApi.json


def _text(value: object) -> str | None:
    """A field as text, blank as unset, so a missing name reads as ours does."""
    return value if isinstance(value, str) and value else None


def _role(item: Mapping[str, Any]) -> str | None:
    fields = item.get("custom_fields")
    return _text(fields.get(ROLE_FIELD)) if isinstance(fields, dict) else None


def _tags(item: Mapping[str, Any]) -> frozenset[str]:
    """A contact's tag names, whether Emailit lists them as names or as
    objects with a ``name``."""
    found = item.get("tags")
    names = (
        each.get("name") if isinstance(each, Mapping) else each
        for each in (found if isinstance(found, list) else ())
    )
    return frozenset(name for name in names if isinstance(name, str) and name)


def _observed(audience_id: str, item: Mapping[str, Any]) -> ObservedSubscriber:
    return ObservedSubscriber(
        audience=audience_id,
        subscribed=item.get("subscribed") is True,
        first_name=_text(item.get("first_name")),
        last_name=_text(item.get("last_name")),
        role=_role(item),
    )


def sending(audiences: AudiencesPort | None) -> AudiencesPort | None:
    """``audiences`` when a provider is behind it, else ``None``: the one
    check for whether anything queued for Emailit can be sent now."""
    return audiences if audiences is not None and audiences.configured else None


class GuardedAudiences:
    """Emailit outside production (decision 378): an address ``reaches`` refuses
    is never sent, and each such call is a logged no-op, as if Emailit had no
    contact for it. Listing shows only the addresses it passes."""

    configured = True

    def __init__(self, inner: AudiencesPort, reaches: Reach) -> None:
        self._inner = inner
        self._reaches = reaches

    def _passes(self, email: str, operation: str) -> bool:
        return not withheld(self._reaches, email, "emailit", operation)

    def upsert_contact(self, contact: AudienceContact) -> None:
        if self._passes(contact.email, "upsert_contact"):
            self._inner.upsert_contact(contact)

    def add_to_audience(self, email: str, audience_id: str) -> AudienceOutcome:
        if self._passes(email, "add_to_audience"):
            return self._inner.add_to_audience(email, audience_id)
        return AudienceOutcome.SKIPPED_OUTSIDE_PRODUCTION

    def add_tags(self, email: str, tags: Sequence[str]) -> None:
        if self._passes(email, "add_tags"):
            self._inner.add_tags(email, tags)

    def tag_contact(self, email: str, tags: Sequence[str]) -> AudienceOutcome:
        if self._passes(email, "tag_contact"):
            return self._inner.tag_contact(email, tags)
        return AudienceOutcome.SKIPPED_OUTSIDE_PRODUCTION

    def untag_contact(self, email: str, tags: Sequence[str]) -> AudienceOutcome:
        if self._passes(email, "untag_contact"):
            return self._inner.untag_contact(email, tags)
        return AudienceOutcome.SKIPPED_OUTSIDE_PRODUCTION

    def retag(self, email: str, tag: str, audience_id: str) -> AudienceOutcome:
        if self._passes(email, "retag"):
            return self._inner.retag(email, tag, audience_id)
        return AudienceOutcome.SKIPPED_OUTSIDE_PRODUCTION

    def remove_tags(self, email: str, tags: Sequence[str]) -> None:
        if self._passes(email, "remove_tags"):
            self._inner.remove_tags(email, tags)

    def remove_from_audience(self, email: str, audience_id: str) -> bool:
        if self._passes(email, "remove_from_audience"):
            return self._inner.remove_from_audience(email, audience_id)
        return False

    def standing(self, email: str, audience_id: str) -> AudienceOutcome | None:
        if self._passes(email, "standing"):
            return self._inner.standing(email, audience_id)
        return None

    def subscribers(self, audience_id: str) -> Iterator[tuple[str, ObservedSubscriber]]:
        return (item for item in self._inner.subscribers(audience_id) if self._reaches(item[0]))

    def listed_contacts(self) -> Iterator[tuple[str, ObservedContact]]:
        return (item for item in self._inner.listed_contacts() if self._reaches(item[0]))

    def delete_contact(self, email: str) -> None:
        if self._passes(email, "delete_contact"):
            self._inner.delete_contact(email)

    def stop_marketing(self, email: str) -> bool:
        if self._passes(email, "stop_marketing"):
            return self._inner.stop_marketing(email)
        return False

    def resume_marketing(self, email: str) -> bool:
        if self._passes(email, "resume_marketing"):
            return self._inner.resume_marketing(email)
        return False


def audiences_for(settings: Settings) -> AudiencesPort:
    """Emailit when a key is set, otherwise `NullAudiences`; outside production
    behind `recipient_guard`. The one place any of them is chosen."""
    api = emailit_api(settings)
    if api is None:
        return NullAudiences()
    reaches = recipient_guard(settings)
    if reaches is None:
        return EmailitAudiences(api)
    return GuardedAudiences(EmailitAudiences(api), reaches)
