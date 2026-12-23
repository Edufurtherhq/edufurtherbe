"""Which emails the admin Emails pages call Live (decision 321).

An email is Live when its mapped Loops template is the shared one: it shows one
of the lines (`marks_shared`). Anything else, and anything unknown, reads only.
"""

from __future__ import annotations

import pytest
from pydantic import SecretStr

from app.api.deps import admin_emails
from app.core.config import Settings
from app.core.errors import UpstreamError
from app.domain.notifications import Notification
from app.infra.clients.notifications import ProviderTemplates, TemplateRoute

GRANTED = Notification.CREDITS_GRANTED
RENEWED = Notification.CREDITS_RENEWED


class Declared:
    def __init__(self, by_template: dict[str, set[str]], fail: bool = False) -> None:
        self.by_template = by_template
        self.fail = fail

    def declared(self, route: TemplateRoute) -> frozenset[str]:
        if self.fail:
            raise UpstreamError("Loops is down")
        return frozenset(self.by_template.get(route.id, set()))


def settings(**templates: str) -> Settings:
    return Settings(_env_file=None, loops_api_key=SecretStr("k"), email_templates=templates)


def test_only_an_email_on_the_shared_template_is_live(monkeypatch: pytest.MonkeyPatch) -> None:
    found = Declared({"shared": {"emailSubject", "creditCount"}, "old": {"creditCount"}})
    monkeypatch.setattr(admin_emails, "template_variables", lambda _s: found)
    live = admin_emails._live(settings(credits_granted="shared", credits_renewed="old"))
    assert live == frozenset({GRANTED})


def test_an_email_with_no_template_is_not_live(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        admin_emails, "template_variables", lambda _s: Declared({"shared": {"emailHeading"}})
    )
    assert admin_emails._live(settings(credits_renewed="shared")) == frozenset({RENEWED})


def test_no_provider_means_nothing_is_live(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admin_emails, "template_variables", lambda _s: None)
    assert admin_emails._live(settings(credits_granted="shared")) == frozenset()


def test_loops_down_is_an_upstream_error_not_an_email_not_set_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(admin_emails, "template_variables", lambda _s: Declared({}, fail=True))
    with pytest.raises(UpstreamError):
        admin_emails._live(settings(credits_granted="shared"))


class ById:
    """One sender's templates, keyed by the id without its prefix."""

    def __init__(self, by_template: dict[str, set[str]]) -> None:
        self.by_template = by_template

    def declared(self, template: str) -> frozenset[str]:
        return frozenset(self.by_template.get(template, set()))


def test_an_emailit_template_is_asked_of_emailit(monkeypatch: pytest.MonkeyPatch) -> None:
    """An ``emailit:`` value is read from Emailit's templates, by its bare id,
    and Loops is never asked about it."""
    found = ProviderTemplates(
        {"loops": ById({"tem_x": {"emailSubject"}}), "emailit": ById({"tem_x": {"emailSubject"}})}
    )
    monkeypatch.setattr(admin_emails, "template_variables", lambda _s: found)
    live = admin_emails._live(settings(credits_renewed="emailit:tem_x", credits_granted="tem_y"))
    assert live == frozenset({RENEWED})


def test_an_email_routed_to_a_sender_with_no_key_is_not_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No send would use it, so its lines are not editable as Live."""
    found = ProviderTemplates({"loops": ById({"tem_x": {"emailSubject"}})})
    monkeypatch.setattr(admin_emails, "template_variables", lambda _s: found)
    assert admin_emails._live(settings(credits_renewed="emailit:tem_x")) == frozenset()
