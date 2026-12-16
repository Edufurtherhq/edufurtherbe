"""A recording `AudiencesPort`, shared by every test that reaches Emailit
through the port rather than over HTTP (the account purge, the thank-you
seeding). The HTTP adapter itself is tested in `test_emailit_audiences.py`."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from typing import Any

import httpx

from app.domain.member_sync import ObservedContact, ObservedSubscriber
from app.infra.clients.emailit_audiences import AudienceContact, AudienceOutcome, EmailitError


class FakeAudiences:
    """Records each call, in order, in ``calls``. ``fail_for`` makes every call
            for those addresses raise; ``fail_at_call`` makes only the nth call (from 1)
            raise ``error``; ``outcome`` is what `add_to_audience` answers; ``listed`` is
        what `subscribers` lists, by audience; ``standings`` what `standing`
    answers, by ``(email, audience)`` (``None``, not a member, otherwise);
    ``missing`` the addresses `tag_contact` and `untag_contact` find no
    contact for; ``held`` what `listed_contacts` lists, by address (by default each
    ``listed`` membership's role and tags, so a test that sets only ``listed``
    reads the same from both)."""

    configured = True

    def __init__(
        self,
        *,
        fail_for: Sequence[str] = (),
        fail_all: bool = False,
        fail_at_call: int | None = None,
        error: Exception | None = None,
        outcome: AudienceOutcome = AudienceOutcome.ADDED,
        listed: Mapping[str, Sequence[tuple[str, ObservedSubscriber]]] | None = None,
        standings: Mapping[tuple[str, str], AudienceOutcome] | None = None,
        missing: Sequence[str] = (),
        held: Mapping[str, ObservedContact] | None = None,
    ) -> None:
        self.contacts: list[AudienceContact] = []
        self.added: list[tuple[str, str]] = []
        self.tags: list[tuple[str, tuple[str, ...]]] = []
        self.retagged: list[tuple[str, str]] = []
        self.retag_audiences: list[str] = []
        self.deleted: list[str] = []
        self.untagged: list[tuple[str, tuple[str, ...]]] = []
        self.removed: list[tuple[str, str]] = []
        self.stopped: list[str] = []
        self.resumed: list[str] = []
        self.listed = dict(listed or {})
        self.standings = dict(standings or {})
        self.calls: list[str] = []
        self.fail_for = set(fail_for)
        self.fail_all = fail_all
        self.fail_at_call = fail_at_call
        self.error = error or EmailitError("emailit POST failed with 500")
        self.outcome = outcome
        self.missing = set(missing)
        self.held = dict(held) if held is not None else None

    def _check(self, method: str, email: str) -> None:
        self.calls.append(method)
        if self.fail_all or email in self.fail_for or len(self.calls) == self.fail_at_call:
            raise self.error

    def upsert_contact(self, contact: AudienceContact) -> None:
        self._check("upsert_contact", contact.email)
        self.contacts.append(contact)

    def add_to_audience(self, email: str, audience_id: str) -> AudienceOutcome:
        self._check("add_to_audience", email)
        self.added.append((email, audience_id))
        return self.outcome

    def add_tags(self, email: str, tags: Sequence[str]) -> None:
        self._check("add_tags", email)
        self.tags.append((email, tuple(tags)))

    def tag_contact(self, email: str, tags: Sequence[str]) -> AudienceOutcome:
        """`NO_CONTACT` for an address in ``missing``, else tagged."""
        self._check("tag_contact", email)
        if email in self.missing:
            return AudienceOutcome.NO_CONTACT
        self.tags.append((email, tuple(tags)))
        return AudienceOutcome.ADDED

    def untag_contact(self, email: str, tags: Sequence[str]) -> AudienceOutcome:
        """`NO_CONTACT` for an address in ``missing``, else untagged."""
        self._check("untag_contact", email)
        if email in self.missing:
            return AudienceOutcome.NO_CONTACT
        self.untagged.append((email, tuple(tags)))
        return AudienceOutcome.REMOVED

    def retag(self, email: str, tag: str, audience_id: str) -> AudienceOutcome:
        """Answers ``outcome``; retagged only when that is ``ADDED``."""
        self._check("retag", email)
        if self.outcome is AudienceOutcome.ADDED:
            self.retagged.append((email, tag))
            self.retag_audiences.append(audience_id)
        return self.outcome

    def delete_contact(self, email: str) -> None:
        self._check("delete_contact", email)
        self.deleted.append(email)

    def stop_marketing(self, email: str) -> bool:
        """``False`` for an address in ``missing``, else recorded."""
        self._check("stop_marketing", email)
        if email in self.missing:
            return False
        self.stopped.append(email)
        return True

    def resume_marketing(self, email: str) -> bool:
        """``False`` for an address in ``missing``, else recorded."""
        self._check("resume_marketing", email)
        if email in self.missing:
            return False
        self.resumed.append(email)
        return True

    def remove_tags(self, email: str, tags: Sequence[str]) -> None:
        self._check("remove_tags", email)
        self.untagged.append((email, tuple(tags)))

    def remove_from_audience(self, email: str, audience_id: str) -> bool:
        self._check("remove_from_audience", email)
        self.removed.append((email, audience_id))
        return True

    def standing(self, email: str, audience_id: str) -> AudienceOutcome | None:
        self._check("standing", email)
        return self.standings.get((email, audience_id))

    def subscribers(self, audience_id: str) -> Iterator[tuple[str, ObservedSubscriber]]:
        self.calls.append("subscribers")
        if self.fail_all:
            raise self.error
        return iter(self.listed.get(audience_id, ()))

    def listed_contacts(self) -> Iterator[tuple[str, ObservedContact]]:
        self.calls.append("listed_contacts")
        if self.fail_all:
            raise self.error
        if self.held is not None:
            return iter(self.held.items())
        return iter(
            {
                email: ObservedContact(found.role, found.tags)
                for each in self.listed.values()
                for email, found in each
            }.items()
        )


def template_response(found: Mapping[str, Any] | None) -> httpx.Response:
    """Emailit's answer to ``GET /templates/:id`` as its docs give it: ``200``
    with the template in ``data``, or ``404`` with a top-level ``message``
    (https://emailit.com/docs/api-reference/templates/get)."""
    if found is None:
        return httpx.Response(404, json={"message": "Template not found"})
    return httpx.Response(200, json={"data": dict(found)})
