"""A recording `AudiencesPort`, shared by every test that reaches Emailit
through the port rather than over HTTP (the account purge, the thank-you
seeding). The HTTP adapter itself is tested in `test_emailit_audiences.py`."""

from __future__ import annotations

from collections.abc import Sequence

from app.infra.clients.emailit_audiences import AudienceContact, AudienceOutcome, EmailitError


class FakeAudiences:
    """Records each call. ``fail_for`` makes every call for those addresses
    raise; ``outcome`` is what `add_to_audience` answers."""

    def __init__(
        self,
        *,
        fail_for: Sequence[str] = (),
        fail_all: bool = False,
        outcome: AudienceOutcome = AudienceOutcome.ADDED,
    ) -> None:
        self.contacts: list[AudienceContact] = []
        self.added: list[tuple[str, str]] = []
        self.tags: list[tuple[str, tuple[str, ...]]] = []
        self.deleted: list[str] = []
        self.fail_for = set(fail_for)
        self.fail_all = fail_all
        self.outcome = outcome

    def _check(self, email: str) -> None:
        if self.fail_all or email in self.fail_for:
            raise EmailitError("emailit POST failed with 500")

    def upsert_contact(self, contact: AudienceContact) -> None:
        self._check(contact.email)
        self.contacts.append(contact)

    def add_to_audience(self, email: str, audience_id: str) -> AudienceOutcome:
        self._check(email)
        self.added.append((email, audience_id))
        return self.outcome

    def add_tags(self, email: str, tags: Sequence[str]) -> None:
        self._check(email)
        self.tags.append((email, tuple(tags)))

    def delete_contact(self, email: str) -> None:
        self._check(email)
        self.deleted.append(email)
