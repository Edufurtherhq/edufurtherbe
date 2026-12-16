"""Outside production, a shared platform reaches only listed addresses
(decision 378).

Emailit is one workspace and Loops one team for staging and production, so a
staging account whose address is a real person's would change that person's
contact or email them. Every test drives the real factory (`audiences_for`,
`live_notifier`, `loops_contacts_for`) over an `httpx.MockTransport`, so "no
call" means no request left the process.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from app.core.config import Settings
from app.core.errors import ConfigurationError
from app.domain.email_registry import sample_context
from app.domain.notifications import Channel, Notification
from app.infra.clients import emailit, loops_contacts
from app.infra.clients.emailit_audiences import (
    AudienceContact,
    AudienceOutcome,
    EmailitAudiences,
    audiences_for,
)
from app.infra.clients.notifications import email_bcc_gaps, live_notifier
from app.infra.clients.shared_platforms import recipient_guard
from app.main import create_app

LISTED = "owner.test@edufurther.example"
STRANGER = "real.person@example.org"
AUDIENCE = "aud_x"
RENEWED = Notification.CREDITS_RENEWED
APPLICATION = Notification.MENTOR_APPLICATION_RECEIVED


def settings(environment: str, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "environment": environment,
        "emailit_api_key": SecretStr("emailit-key"),
        "nonprod_allowed_recipients": [LISTED],
    }
    return Settings(_env_file=None, **(values | overrides))  # type: ignore[call-arg]


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """Every request to Emailit or Loops; each answers `200 {}`."""
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={})

    def client(_timeout: object) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(handle))

    monkeypatch.setattr(emailit, "shared", client)
    monkeypatch.setattr(loops_contacts, "shared", client)
    return requests


# --- the rule ------------------------------------------------------------


def test_production_has_no_guard() -> None:
    assert recipient_guard(settings("production")) is None


@pytest.mark.parametrize("environment", ["staging", "local", "ci"])
def test_outside_production_only_a_listed_address_passes(environment: str) -> None:
    reaches = recipient_guard(settings(environment))

    assert reaches is not None
    assert reaches(LISTED)
    assert reaches(f"  {LISTED.upper()} ")  # stored form: trimmed, lower case
    assert not reaches(STRANGER)
    # Not a suffix, a domain or a prefix match: the exact address only.
    assert not reaches(f"x{LISTED}")
    assert not reaches("other@edufurther.example")


def plus_guard(entry: str) -> Any:
    reaches = recipient_guard(settings("staging", nonprod_allowed_recipients=[entry]))
    assert reaches is not None
    return reaches


@pytest.mark.parametrize(
    "candidate",
    [
        "theproductlog@gmail.com",
        "theproductlog+mentor1@gmail.com",
        "THEPRODUCTLOG+X@GMAIL.COM",
        " theproductlog+a+b@gmail.com ",  # cut at the first "+"
    ],
)
def test_a_listed_address_also_passes_its_plus_variants(candidate: str) -> None:
    """Owner, 2026-12-03: one listed inbox, any number of staging accounts."""
    assert plus_guard("theproductlog@gmail.com")(candidate)


@pytest.mark.parametrize(
    "candidate",
    [
        "theproductlogx@gmail.com",
        "theproductlog+a@other.com",
        "other+theproductlog@gmail.com",
        "the.productlog@gmail.com",  # no Gmail dot-folding
        "theproductlog+a@gmail.com.evil.example",
    ],
)
def test_a_plus_variant_must_match_the_entry_exactly_otherwise(candidate: str) -> None:
    assert not plus_guard("theproductlog@gmail.com")(candidate)


@pytest.mark.parametrize("candidate", ["a+foo@evil.com@x.com", "a@evil.com@x.com", "a+foo"])
def test_the_plus_rule_needs_exactly_one_at_sign(candidate: str) -> None:
    """Anything that is not one local part and one domain fails closed."""
    assert not plus_guard("a@x.com")(candidate)


@pytest.mark.parametrize("candidate", ["a@x.com", "a+c@x.com"])
def test_an_entry_with_a_plus_matches_only_itself(candidate: str) -> None:
    reaches = plus_guard("a+b@x.com")

    assert reaches("a+b@x.com")
    assert not reaches(candidate)


def test_a_listed_entry_is_compared_in_its_stored_form() -> None:
    reaches = recipient_guard(
        settings("staging", nonprod_allowed_recipients=[" Owner.Test@X.example "])
    )

    assert reaches is not None and reaches("owner.test@x.example")


def test_an_empty_list_reaches_nobody() -> None:
    reaches = recipient_guard(settings("staging", nonprod_allowed_recipients=[]))

    assert reaches is not None and not reaches(LISTED)


def test_the_list_takes_a_comma_separated_value_and_refuses_a_non_address() -> None:
    listed = Settings(  # type: ignore[call-arg]
        _env_file=None, nonprod_allowed_recipients=f"{LISTED}, b@edufurther.example"
    )
    assert [str(a) for a in listed.nonprod_allowed_recipients] == [LISTED, "b@edufurther.example"]
    for domain_only in ("@gmail.com", "gmail.com"):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, nonprod_allowed_recipients=domain_only)  # type: ignore[call-arg]


# --- Emailit audiences -----------------------------------------------------


def test_staging_sends_emailit_nothing_about_an_unlisted_address(
    seen: list[httpx.Request], caplog: pytest.LogCaptureFixture
) -> None:
    port = audiences_for(settings("staging"))
    caplog.set_level(logging.INFO, logger="app.infra.clients.shared_platforms")

    port.upsert_contact(AudienceContact(email=STRANGER))
    port.add_tags(STRANGER, ["video-received"])
    port.remove_tags(STRANGER, ["x"])
    port.delete_contact(STRANGER)
    added = port.add_to_audience(STRANGER, AUDIENCE)
    retagged = port.retag(STRANGER, "x", AUDIENCE)
    tagged = port.tag_contact(STRANGER, ["video-received"])
    untagged = port.untag_contact(STRANGER, ["video-approved"])

    assert seen == []
    assert added is AudienceOutcome.SKIPPED_OUTSIDE_PRODUCTION
    assert tagged is AudienceOutcome.SKIPPED_OUTSIDE_PRODUCTION
    assert untagged is AudienceOutcome.SKIPPED_OUTSIDE_PRODUCTION
    assert retagged is AudienceOutcome.SKIPPED_OUTSIDE_PRODUCTION
    assert port.standing(STRANGER, AUDIENCE) is None
    assert port.remove_from_audience(STRANGER, AUDIENCE) is False
    assert port.stop_marketing(STRANGER) is False
    assert port.resume_marketing(STRANGER) is False
    assert seen == []
    assert port.configured is True
    skipped = [r for r in caplog.records if r.getMessage() == "shared platform call skipped"]
    assert [r.operation for r in skipped][:2] == ["upsert_contact", "add_tags"]  # type: ignore[attr-defined]
    assert {r.vendor for r in skipped} == {"emailit"}  # type: ignore[attr-defined]
    # Never the address, in the message or its fields.
    assert STRANGER not in caplog.text
    assert all(STRANGER not in str(vars(r)) for r in skipped)


def test_staging_still_reaches_a_listed_address(seen: list[httpx.Request]) -> None:
    port = audiences_for(settings("staging"))

    port.add_tags(LISTED.upper(), ["video-received"])
    port.delete_contact(LISTED)
    tagged = port.tag_contact(LISTED, ["video-received"])
    resumed = port.resume_marketing(LISTED)

    assert [r.method for r in seen] == ["POST", "DELETE", "GET", "POST", "POST"]
    assert resumed is True
    assert tagged is AudienceOutcome.ADDED
    assert "owner.test%40edufurther.example" in str(seen[0].url)


def test_staging_lists_only_listed_subscribers(monkeypatch: pytest.MonkeyPatch) -> None:
    page = {
        "data": [
            {"email": STRANGER, "subscribed": True},
            {"email": LISTED, "subscribed": True},
        ]
    }

    def client(_timeout: object) -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=page))
        )

    monkeypatch.setattr(emailit, "shared", client)

    listed = [email for email, _ in audiences_for(settings("staging")).subscribers(AUDIENCE)]

    assert listed == [LISTED]


def test_staging_lists_only_listed_contacts(monkeypatch: pytest.MonkeyPatch) -> None:
    page = {
        "data": [
            {"email": STRANGER, "custom_fields": {"role": "mentee"}},
            {"email": LISTED, "custom_fields": {"role": "mentor"}},
        ]
    }

    def client(_timeout: object) -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=page))
        )

    monkeypatch.setattr(emailit, "shared", client)

    listed = [email for email, _ in audiences_for(settings("staging")).listed_contacts()]

    assert listed == [LISTED]


def test_production_reaches_any_address(seen: list[httpx.Request]) -> None:
    port = audiences_for(settings("production"))

    assert isinstance(port, EmailitAudiences)
    port.add_tags(STRANGER, ["video-received"])

    assert len(seen) == 1


# --- transactional email ---------------------------------------------------


class Recorder:
    def __init__(self) -> None:
        self.to: list[str] = []

    def send(self, **kwargs: Any) -> None:
        self.to.append(kwargs["to"])


def _send(environment: str, to: str) -> list[str]:
    configured = settings(
        environment,
        loops_api_key=SecretStr("loops-key"),
        email_templates={str(RENEWED): "emailit:tem_x", str(APPLICATION): "loops:cm_x"},
    )
    notifier = live_notifier(configured)
    assert notifier is not None
    emailit_sender, loops_sender = Recorder(), Recorder()
    notifier._senders = {"emailit": emailit_sender, "loops": loops_sender}  # type: ignore[dict-item]
    for notification in (RENEWED, APPLICATION):
        notifier.send(
            notification=notification,
            channel=Channel.EMAIL,
            to=to,
            context=sample_context(notification, "default"),
            idempotency_key="row-1",
        )
    return emailit_sender.to + loops_sender.to


def test_staging_sends_neither_sender_an_unlisted_recipient() -> None:
    """Skipped, not failed: the drain marks the row done, as the null notifier does."""
    assert _send("staging", STRANGER) == []


def test_staging_sends_both_senders_a_listed_recipient() -> None:
    assert _send("staging", LISTED) == [LISTED, LISTED]


def test_production_sends_any_recipient() -> None:
    assert _send("production", STRANGER) == [STRANGER, STRANGER]


# --- Loops contacts ----------------------------------------------------------


@pytest.mark.parametrize(
    ("environment", "address", "calls"),
    [("staging", STRANGER, 0), ("staging", LISTED, 1), ("production", STRANGER, 1)],
)
def test_a_purge_deletes_a_loops_contact_only_where_it_may(
    seen: list[httpx.Request], environment: str, address: str, calls: int
) -> None:
    contacts = loops_contacts.loops_contacts_for(
        settings(environment, loops_api_key=SecretStr("loops-key"))
    )
    assert contacts is not None

    contacts.delete(address)

    assert len(seen) == calls


# --- start-up: a BCC the guard does not see ----------------------------------


def test_staging_refuses_to_start_with_an_unlisted_bcc() -> None:
    """A BCC rides on a listed member's email, so it would reach whoever it names."""
    refused = settings("staging", email_bcc={str(APPLICATION): "team@edufurther.example"})

    assert any("NONPROD_ALLOWED_RECIPIENTS" in gap for gap in email_bcc_gaps(refused))
    with pytest.raises(ConfigurationError, match="NONPROD_ALLOWED_RECIPIENTS"):
        create_app(refused)


def test_one_unlisted_address_among_listed_ones_still_refuses() -> None:
    mixed = settings("staging", email_bcc={str(APPLICATION): f"{LISTED}, team@edufurther.example"})

    assert any("NONPROD_ALLOWED_RECIPIENTS" in gap for gap in email_bcc_gaps(mixed))


def test_a_listed_bcc_or_production_or_no_emailit_key_starts() -> None:
    bcc = {str(APPLICATION): f"{LISTED}, also@edufurther.example"}
    listed = settings(
        "staging",
        email_bcc=bcc,
        nonprod_allowed_recipients=[LISTED, "also@edufurther.example"],
    )
    keyless = settings("staging", email_bcc=bcc, emailit_api_key=None)

    assert email_bcc_gaps(listed) == []
    assert email_bcc_gaps(keyless) == []
    assert not any(
        "NONPROD" in gap for gap in email_bcc_gaps(settings("production", email_bcc=bcc))
    )
    assert create_app(listed).state.settings is listed
