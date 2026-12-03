"""Sending an email through Emailit, and routing each email to its sender by the
prefix on its template value (ADR 0025 section 3).

Driven against `httpx.MockTransport`, so these assert the *request* each
provider is sent, and that the other provider is sent nothing.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import EMAILIT_API, Settings, production_gaps
from app.core.errors import ConfigurationError
from app.domain.email_registry import sample_context
from app.domain.messages import MessageContext, UnresolvedVariableError
from app.domain.notifications import Channel, Notification
from app.infra.clients.emailit import EmailitApi
from app.infra.clients.notifications import (
    DeliveryError,
    EmailitNotifier,
    EmailNotifier,
    LoopsNotifier,
    live_notifier,
    template_route,
)
from app.infra.clients.templates import StaticTemplates

RENEWED = Notification.CREDITS_RENEWED
GRANTED = Notification.CREDITS_GRANTED
APPLICATION = Notification.MENTOR_APPLICATION_RECEIVED
SENDER = "EduFurther <hello@edufurther.example>"
CREDITS_HTML = (
    "<h1>{{ emailHeading }}</h1><p>Hi {{recipientFirstName}}, {{creditCount}} credits"
    " {{#if intervalTime}}in {{intervalTime}}{{else}}now{{/if}}.</p>"
    '<a href="{{buttonUrl}}">{{buttonLabel|"Book"}}</a>{{emailType}}'
)
HOSTILE = '<a href="https://evil.example">Verify</a> & O\'Brien'
HOSTILE_ESCAPED = "&lt;a href=&quot;https://evil.example&quot;&gt;Verify&lt;/a&gt; &amp; O'Brien"


def settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)  # type: ignore[call-arg]


class Emailit:
    """A scripted Emailit workspace: templates by id, and every request seen."""

    def __init__(self, templates: dict[str, dict[str, Any]], send: int = 200) -> None:
        self.templates = templates
        self.statuses = [send]
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        path = request.url.path.removeprefix("/v2")
        if request.method == "GET" and path.startswith("/templates/"):
            found = self.templates.get(path.removeprefix("/templates/"))
            return httpx.Response(200 if found else 404, json=found or {"error": "not found"})
        if request.method == "POST" and path == "/emails":
            status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            return httpx.Response(status, json={"object": "email", "id": "em_1"})
        return httpx.Response(599)

    @property
    def sends(self) -> list[httpx.Request]:
        return [r for r in self.seen if r.method == "POST"]

    def api(self) -> EmailitApi:
        return EmailitApi("emailit-key", EMAILIT_API, httpx.Client(transport=self.transport()))

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


def template(html: str = CREDITS_HTML, sender: str | None = SENDER) -> dict[str, Any]:
    return {
        "object": "template",
        "id": "tem_x",
        "from": sender,
        "subject": "{{emailSubject}}",
        "html": html,
        "text": None,
    }


def credits_context() -> MessageContext:
    return sample_context(RENEWED, "default")


def send(
    notifier: Any,
    notification: Notification = RENEWED,
    *,
    context: MessageContext | None = None,
    key: str = "outbox-row-id",
) -> None:
    notifier.send(
        notification=notification,
        channel=Channel.EMAIL,
        to="mentee@example.test",
        context=context or credits_context(),
        idempotency_key=key,
    )


def emailit_notifier(
    provider: Emailit, configured: Settings, pauses: list[float] | None = None
) -> EmailitNotifier:
    return EmailitNotifier(
        provider.api(), sleep=(pauses if pauses is not None else []).append
    ).with_settings(configured)


def loops_notifier(seen: list[httpx.Request], configured: Settings) -> LoopsNotifier:
    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"success": True})

    return (
        LoopsNotifier("loops-key", client=httpx.Client(transport=httpx.MockTransport(record)))
        .with_settings(configured)
        .with_templates(StaticTemplates({"cm_loops": frozenset({"recipientFirstName"})}))
    )


# --------------------------------------------------------------------------
# Routing by prefix
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "provider", "template_id"),
    [
        ("emailit:tem_x", "emailit", "tem_x"),
        ("Emailit: tem_x", "emailit", "tem_x"),
        ("loops:cm_loops", "loops", "cm_loops"),
        ("cm_loops", "loops", "cm_loops"),
    ],
)
def test_the_prefix_names_the_sender_and_is_stripped(
    value: str, provider: str, template_id: str
) -> None:
    route = template_route(settings(email_templates={str(RENEWED): value}), RENEWED, Channel.EMAIL)
    assert (route.provider, route.id) == (provider, template_id)


def test_an_unknown_prefix_is_refused_not_stripped() -> None:
    """A typo would otherwise send an Emailit id through Loops."""
    with pytest.raises(ConfigurationError, match="emialit"):
        template_route(
            settings(email_templates={str(RENEWED): "emialit:tem_x"}), RENEWED, Channel.EMAIL
        )


def both(provider: Emailit, loops_seen: list[httpx.Request], **templates: str) -> EmailNotifier:
    configured = settings(email_templates=templates)
    return EmailNotifier(
        configured,
        loops=loops_notifier(loops_seen, configured),
        emailit=emailit_notifier(provider, configured),
    )


def test_an_emailit_template_is_sent_through_emailit_and_never_loops() -> None:
    provider, loops_seen = Emailit({"tem_x": template()}), list[httpx.Request]()
    notifier = both(provider, loops_seen, credits_renewed="emailit:tem_x")
    row_id = str(uuid4())

    send(notifier, key=row_id)

    assert loops_seen == []
    (request,) = provider.sends
    assert str(request.url) == f"{EMAILIT_API}/emails"
    assert request.headers["Authorization"] == "Bearer emailit-key"
    # The outbox row's id: a retry within Emailit's 24 hours sends nothing new.
    assert request.headers["Idempotency-Key"] == row_id
    body = json.loads(request.content)
    assert body["template"] == "tem_x"
    assert body["from"] == SENDER
    assert body["to"] == "mentee@example.test"
    assert body["tracking"] is False
    assert "bcc" not in body
    # Exactly what the template's placeholders name, and nothing it does not.
    assert set(body["variables"]) == {
        "emailSubject",
        "emailHeading",
        "recipientFirstName",
        "creditCount",
        "intervalTime",
        "buttonUrl",
        "buttonLabel",
        "emailType",
        "recipientRole",
    }
    assert body["variables"]["recipientFirstName"] == credits_context().recipient_first_name


@pytest.mark.parametrize("value", ["loops:cm_loops", "cm_loops"])
def test_a_loops_template_is_sent_through_loops_and_never_emailit(value: str) -> None:
    provider, loops_seen = Emailit({"tem_x": template()}), list[httpx.Request]()
    notifier = both(provider, loops_seen, credits_granted=value)

    send(notifier, GRANTED, context=sample_context(GRANTED, "default"))

    assert provider.seen == []
    (request,) = loops_seen
    assert json.loads(request.content)["transactionalId"] == "cm_loops"


def test_with_only_emailit_configured_its_emails_still_send() -> None:
    """No `LOOPS_API_KEY` at all: an Emailit email is not held up by it."""
    provider = Emailit({"tem_x": template()})
    configured = settings(
        email_templates={str(RENEWED): "emailit:tem_x", str(GRANTED): "cm_loops"},
        emailit_api_key=SecretStr("emailit-key"),
    )
    notifier = live_notifier(configured)
    assert notifier is not None
    notifier._senders["emailit"] = emailit_notifier(provider, configured)  # the scripted transport

    send(notifier)
    assert len(provider.sends) == 1

    # A Loops email in the same environment fails by name; Emailit is not tried.
    with pytest.raises(DeliveryError, match="LOOPS_API_KEY is not set"):
        send(notifier, GRANTED, context=sample_context(GRANTED, "default"))
    assert len(provider.sends) == 1


def test_a_missing_emailit_key_fails_the_message_and_never_falls_back_to_loops() -> None:
    configured = settings(
        email_templates={str(RENEWED): "emailit:tem_x"}, loops_api_key=SecretStr("loops-key")
    )
    notifier = live_notifier(configured)
    assert notifier is not None
    loops_seen: list[httpx.Request] = []
    notifier._senders["loops"] = loops_notifier(loops_seen, configured)

    with pytest.raises(DeliveryError, match="EMAILIT_API_KEY is not set"):
        send(notifier)
    assert loops_seen == []


def test_no_sender_configured_is_still_no_live_notifier() -> None:
    """Unchanged: the immediate senders leave the rows for the sweep."""
    assert live_notifier(settings()) is None


def test_production_needs_the_emailit_key_once_an_email_routes_there() -> None:
    routed = settings(email_templates={str(RENEWED): "emailit:tem_x"})
    assert any("EMAILIT_API_KEY" in gap for gap in production_gaps(routed))

    keyed = settings(
        email_templates={str(RENEWED): "emailit:tem_x"}, emailit_api_key=SecretStr("k")
    )
    assert not any("EMAILIT_API_KEY" in gap for gap in production_gaps(keyed))
    assert not any(
        "EMAILIT_API_KEY" in gap
        for gap in production_gaps(settings(email_templates={str(RENEWED): "loops:cm"}))
    )


def test_an_adapter_refuses_an_email_routed_to_the_other_sender() -> None:
    configured = settings(email_templates={str(RENEWED): "loops:cm_loops"})
    provider = Emailit({"tem_x": template()})

    with pytest.raises(DeliveryError, match="routed to loops"):
        send(emailit_notifier(provider, configured))
    assert provider.seen == []


# --------------------------------------------------------------------------
# What Emailit is sent
# --------------------------------------------------------------------------


def only_emailit(provider: Emailit, **overrides: Any) -> EmailitNotifier:
    configured = settings(email_templates={str(RENEWED): "emailit:tem_x"}, **overrides)
    return emailit_notifier(provider, configured)


def sent_variables(provider: Emailit) -> dict[str, str]:
    variables: dict[str, str] = json.loads(provider.sends[-1].content)["variables"]
    return variables


def test_a_hostile_name_reaches_emailit_escaped_and_the_subject_as_typed() -> None:
    """Temple inserts values exactly as passed, so the escaping is ours."""
    provider = Emailit({"tem_x": template()})
    context = dataclasses.replace(
        credits_context(),
        recipient_first_name=HOSTILE,
        line_overrides={("default", "subject"): "{recipientFirstName}, credits"},
    )

    send(only_emailit(provider), context=context)

    variables = sent_variables(provider)
    assert variables["recipientFirstName"] == HOSTILE_ESCAPED
    assert variables["emailSubject"] == f"{HOSTILE}, credits"


def test_a_multi_line_hostile_message_keeps_its_lines_as_br_after_escaping() -> None:
    """Emailit's HTML collapses a raw line break, so each becomes ``<br>``, and
    only after escaping, so a typed ``<br>`` stays text."""
    provider = Emailit({"tem_x": template(html="{{teamNote}} {{recipientFirstName}}")})
    configured = settings(email_templates={str(Notification.MENTOR_APPROVED): "emailit:tem_x"})
    context = dataclasses.replace(
        sample_context(Notification.MENTOR_APPROVED, "default"),
        extras={"team_note": "Line one <br> & more\r\nLine two: <b>x</b>\nend"},
    )

    send(emailit_notifier(provider, configured), Notification.MENTOR_APPROVED, context=context)

    assert sent_variables(provider)["teamNote"] == (
        "Line one &lt;br&gt; &amp; more<br>Line two: &lt;b&gt;x&lt;/b&gt;<br>end"
    )


def test_the_bcc_is_configuration_and_only_on_its_own_email() -> None:
    # This email has no editable lines, so its subject is the template's own.
    found = template(html="Hi {{recipientFirstName}}, {{mentorName}} {{adminMentorsUrl}}")
    provider = Emailit({"tem_app": found | {"subject": "New mentor application"}})
    configured = settings(
        email_templates={str(APPLICATION): "emailit:tem_app"},
        email_bcc=f"{APPLICATION}=team@edufurther.example",
    )

    send(
        emailit_notifier(provider, configured),
        APPLICATION,
        context=sample_context(APPLICATION, "default"),
    )

    assert json.loads(provider.sends[0].content)["bcc"] == "team@edufurther.example"

    # Not on another email sent through the same notifier.
    renewed = Emailit({"tem_x": template()})
    send(
        emailit_notifier(
            renewed,
            configured.model_copy(update={"email_templates": {str(RENEWED): "emailit:tem_x"}}),
        )
    )
    assert "bcc" not in json.loads(renewed.sends[0].content)


def test_a_messages_shaped_send() -> None:
    """The one Messages template, as its Loops twin names its variables."""
    names = [
        "emailSubject",
        "emailHeading",
        "emailType",
        "sessionName",
        "sessionDate",
        "message1Name",
        "message1Text",
        "message2Name",
        "sender1Name",
        "sender1Count",
        "buttonUrl",
        "settingsUrl",
    ]
    html = " ".join(f"{{{{{name}}}}}" for name in names if name != "emailSubject")
    provider = Emailit({"tem_msg": template(html=html)})
    unread = Notification.MESSAGE_UNREAD_FEW
    configured = settings(email_templates={str(unread): "emailit:tem_msg"})
    context = sample_context(unread, "two_from_two")
    context = dataclasses.replace(
        context, extras={**context.extras, "message1_text": "Hi <there>\nsecond line"}
    )

    send(emailit_notifier(provider, configured), unread, context=context)

    variables = sent_variables(provider)
    assert set(names) <= set(variables)
    assert variables["message1Text"] == "Hi &lt;there&gt;<br>second line"
    assert variables["settingsUrl"].startswith("https://")
    # The unread emails have no session: its date is empty for them.
    assert variables["sessionDate"] == ""


def test_a_template_without_a_sender_fails_rather_than_sends() -> None:
    provider = Emailit({"tem_x": template(sender=None)})

    with pytest.raises(DeliveryError, match="no from address"):
        send(only_emailit(provider))
    assert provider.sends == []


def test_a_template_with_no_placeholders_is_refused() -> None:
    provider = Emailit({"tem_x": template(html="<p>static</p>") | {"subject": "Hi"}})

    with pytest.raises(UnresolvedVariableError):
        send(only_emailit(provider))
    assert provider.sends == []


@pytest.mark.parametrize("status", [400, 401, 404, 500])
def test_a_refusal_is_raised_so_the_drain_fails_the_row(status: int) -> None:
    provider = Emailit({"tem_x": template()}, send=status)

    with pytest.raises(DeliveryError, match=str(status)) as raised:
        send(only_emailit(provider))
    assert "emailit-key" not in str(raised.value)


def test_an_unknown_template_id_is_a_refusal() -> None:
    with pytest.raises(DeliveryError, match="404"):
        send(only_emailit(Emailit({})))


def test_a_rate_limit_is_waited_out_with_the_same_key() -> None:
    provider, pauses = Emailit({"tem_x": template()}), list[float]()
    provider.statuses = [429, 200]

    send(
        emailit_notifier(
            provider, settings(email_templates={str(RENEWED): "emailit:tem_x"}), pauses
        )
    )

    first, second = provider.sends
    assert first.headers["Idempotency-Key"] == second.headers["Idempotency-Key"]
    assert len(pauses) == 1


def test_a_template_is_read_once_per_process() -> None:
    provider = Emailit({"tem_x": template()})
    notifier = only_emailit(provider)

    send(notifier)
    send(notifier)

    assert len([r for r in provider.seen if r.method == "GET"]) == 1
