"""A recording `AudiencesPort`, shared by every test that reaches Emailit
through the port rather than over HTTP (the account purge, the thank-you
seeding). The HTTP adapter itself is tested in `test_emailit_audiences.py`."""

from __future__ import annotations

from collections.abc import Sequence

from app.infra.clients.emailit_audiences import AudienceContact, AudienceOutcome, EmailitError


class FakeAudiences:
    """Records each call, in order, in ``calls``. ``fail_for`` makes every call
    for those addresses raise; ``fail_at_call`` makes only the nth call (from 1)
    raise ``error``; ``outcome`` is what `add_to_audience` answers."""

    configured = True

    def __init__(
        self,
        *,
        fail_for: Sequence[str] = (),
        fail_all: bool = False,
        fail_at_call: int | None = None,
        error: Exception | None = None,
        outcome: AudienceOutcome = AudienceOutcome.ADDED,
    ) -> None:
        self.contacts: list[AudienceContact] = []
        self.added: list[tuple[str, str]] = []
        self.tags: list[tuple[str, tuple[str, ...]]] = []
        self.retagged: list[tuple[str, str]] = []
        self.retag_audiences: list[str] = []
        self.deleted: list[str] = []
        self.calls: list[str] = []
        self.fail_for = set(fail_for)
        self.fail_all = fail_all
        self.fail_at_call = fail_at_call
        self.error = error or EmailitError("emailit POST failed with 500")
        self.outcome = outcome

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
