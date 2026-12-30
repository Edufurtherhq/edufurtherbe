"""Telling somebody something, over whichever channel reaches them.

**Two adapters and a null one**, following ``hipolabs`` — a concrete class per
source, structurally interchangeable, with no ``Protocol`` declared because the
call site names the type it wants and duck typing does the rest.

**Loops and Emailit are wired; Zernio is not.** Each email's template value
names its sender (ADR 0025 section 3): ``emailit:tem_...`` goes through
`EmailitNotifier`, ``loops:...`` or no prefix through `LoopsNotifier`, and
`EmailNotifier` routes between them. A sender with no key fails the row by
name; nothing ever falls through to the other one.

Zernio still refuses loudly, because a stub that quietly returned success would
make the first real send the first time anybody discovered the shape was wrong.
It can reach nobody regardless: the three ``phone_*`` columns are deferred.

**The null adapter is the default and it is not a fake.** It records the intent
and delivers nothing, which is exactly the current state of the world — there is
no email provider configured and WhatsApp can reach nobody, because the three
``phone_*`` columns are deferred and the runbook lists phone collection as
post-cutover work. `api_storage` in the test suite takes the same position for
the same reason: a default that works is a default that hides a missing wire.

**The template id is resolved here, not in settings.** ``core`` may import
nothing, so it cannot key its maps on `Notification` — and resolving at the
point of use is what ``ConfigurationError`` prescribes anyway: *"raised where
the setting is consumed rather than at startup, because settings load before a
database is necessarily reachable"*.
"""

from __future__ import annotations

import html
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from app.core.config import EMAILIT, LOOPS, ZERNIO, Settings, env_key, split_template, unset_names
from app.core.errors import AppError, ConfigurationError
from app.domain.email_lines import LINE_VARIABLES
from app.domain.email_registry import READ_BY_ADMINS
from app.domain.enums import EmailLine
from app.domain.messages import LineNote, MessageContext, build_variables
from app.domain.notifications import Channel, Notification
from app.domain.site_requests import INBOX_SETTINGS
from app.infra.clients.emailit import EmailitApi, EmailitError, emailit_api
from app.infra.clients.shared_platforms import Reach, recipient_guard, withheld
from app.infra.clients.templates import (
    EmailitTemplates,
    LoopsTemplates,
    StaticTemplates,
    TemplateVariables,
)
from app.infra.http.client import shared
from app.infra.http.retry import send_with_backoff

__all__ = [
    "PLAIN_TEXT_VARIABLES",
    "DeliveryError",
    "EmailNotifier",
    "EmailitNotifier",
    "LoopsNotifier",
    "NullNotifier",
    "ProviderTemplates",
    "TemplateRoute",
    "ZernioNotifier",
    "email_bcc_gaps",
    "escaped_variables",
    "site_requests_gaps",
    "template_for",
    "template_gap",
    "template_route",
    "template_variables",
]

LOOPS_API = "https://app.loops.so/api/v1/transactional"

#: Long enough for a slow provider, short enough that one message cannot hold a
#: sweep open. A send that times out is retried; a sweep that hangs is not.
TIMEOUT = httpx.Timeout(15.0)

logger = logging.getLogger(__name__)

#: **The variables sent unescaped** (decision 355): only those a
#: template uses solely where Loops treats the value as text and escapes it
#: itself, the subject, its ``<title>`` and the preview text (rendered
#: 2026-11-18). Escaping one of those here would show ``&amp;`` in an inbox.
#: ``emailSubject`` is the backend's subject line and goes nowhere else;
#: ``requestTitle`` is a site form's whole subject (PRD 36), and no more. A
#: variable also used in the body stays escaped even where a subject or
#: preview shows it (``emailHeading`` is the preview text; ``mentorName`` is in
#: a subject), so an ``&``, ``<``, ``>`` or ``"`` there (a name, or an admin's
#: heading such as "Q&A") reads as its entity in the inbox: the body is where a
#: value becomes a link, and a cosmetic slip is the price.
PLAIN_TEXT_VARIABLES = frozenset({LINE_VARIABLES[EmailLine.SUBJECT], "requestTitle"})


def escaped_variables(variables: Mapping[str, str], *, line_breaks: bool = False) -> dict[str, str]:
    """``variables`` as a provider must receive them: HTML-escaped, except
    `PLAIN_TEXT_VARIABLES`. Both senders go through this one rule.

    **Emailit does not escape either**: Temple "inserts values exactly as you
    pass them" (https://emailit.com/docs/templates/temple/), in the subject,
    HTML and text alike. With ``line_breaks`` each line break also becomes
    ``<br>``, for Emailit, whose HTML collapses a raw one where Loops' templates
    keep it with ``white-space: pre-wrap``; the price is a ``<br>`` in the
    plain-text part, as an ``&amp;`` already is there.

    **Loops does not escape data variables in the body** (rendered 2026-11-18):
    a name of ``<a href=...>`` would be a working link in an email somebody
    else reads. Escaped here, at the one place a value leaves for Loops, so a
    new variable is safe by default. ``&``, ``<``, ``>`` and ``"`` (a value in a
    double-quoted attribute, as Loops writes them) are escaped; ``'`` is not,
    since no attribute is single-quoted and a subject or preview showing a
    variable would read "O&#x27;Brien". Line breaks are kept: Loops shows them.
    Our links come out with ``&amp;``, which an ``href`` reads as ``&``.
    """
    return {
        name: value if name in PLAIN_TEXT_VARIABLES else _escaped(value, line_breaks=line_breaks)
        for name, value in variables.items()
    }


def _escaped(value: str, *, line_breaks: bool) -> str:
    escaped = html.escape(value, quote=False).replace('"', "&quot;")
    if not line_breaks:
        return escaped
    return escaped.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")


class DeliveryError(AppError):
    """The message could not be handed to the provider.

    An ``AppError`` so the API layer can map it, though nothing raises it into a
    request yet — every send today comes from a scheduled producer, where the
    right response is a failed run rather than a status code.
    """


@dataclass(frozen=True, slots=True)
class TemplateRoute:
    """Which sender carries a message, and its template id there."""

    provider: str
    id: str


#: The sender a value with no prefix means, per channel.
DEFAULT_PROVIDER = {Channel.EMAIL: LOOPS, Channel.WHATSAPP: ZERNIO}

#: The key each sender needs, as the operator reads it.
PROVIDER_KEYS = {LOOPS: env_key("loops_api_key"), EMAILIT: env_key("emailit_api_key")}


def template_route(
    settings: Settings, notification: Notification, channel: Channel
) -> TemplateRoute:
    """The sender and template id for this message, or an operator-facing failure.

    **Raises rather than falling back.** A missing template has no sensible
    default: sending the wrong message is worse than sending none, and silently
    sending nothing would make a channel look configured when it is not.
    """
    templates = (
        settings.email_templates if channel is Channel.EMAIL else settings.whatsapp_templates
    )
    template = templates.get(str(notification))
    if not template:
        raise ConfigurationError(f"no {channel} template configured for {notification}")
    # **The provider prefix is read here and nowhere else** (ADR 0025), by
    # `split_template`. It exists so a message can move between senders by
    # configuration alone, and an adapter that received it would send a
    # template id no provider knows. A value without one goes to the channel's
    # default sender, so a single-provider deployment need not carry a prefix.
    try:
        provider, template_id = split_template(template)
    except ValueError as exc:
        raise ConfigurationError(f"{notification}: {exc}") from None
    if not template_id:
        raise ConfigurationError(f"no {channel} template configured for {notification}")
    return TemplateRoute(provider or DEFAULT_PROVIDER[channel], template_id)


def template_for(settings: Settings, notification: Notification, channel: Channel) -> str:
    """The provider's id for this message (`template_route` without the sender)."""
    return template_route(settings, notification, channel).id


def template_gap(settings: Settings, notification: Notification) -> str | None:
    """Why this email has no usable template, or ``None`` when it has one: the
    send's own rule (`template_route`), asked before anything is queued."""
    try:
        template_route(settings, notification, Channel.EMAIL)
    except ConfigurationError as exc:
        return str(exc)
    return None


def _variables(
    templates: TemplateVariables, template: str, context: MessageContext
) -> dict[str, str]:
    """**The template says what it needs and this supplies it.** Neither sender
    refuses a missing key (each renders it as nothing), so a name nobody can
    resolve is otherwise invisible: a delivered email reading "Hi , your
    session on ". `build_variables` refuses instead, and the drain records a
    failed row naming the variable."""
    notes: list[LineNote] = []
    try:
        return build_variables(templates.declared(template), context, notes)
    finally:
        # Logged even when a later value refuses, so a broken override is
        # reported rather than lost with the failed send.
        _log_line_notes(notes)


def _routed(
    settings: Settings | None, provider: str, notification: Notification, channel: Channel
) -> str:
    """This message's template id at ``provider``, refusing one routed elsewhere."""
    if channel is not Channel.EMAIL:
        raise DeliveryError(f"{provider} carries email, not {channel}")
    if settings is None:  # pragma: no cover - wiring error, not a runtime one
        raise ConfigurationError(f"the {provider} notifier has no template map")
    route = template_route(settings, notification, channel)
    if route.provider != provider:
        raise DeliveryError(f"{notification} is routed to {route.provider}, not {provider}")
    return route.id


def _log_line_notes(notes: list[LineNote]) -> None:
    """What filling an email's lines worked around (PRD 28, *Sending*): a
    fallback is a warning (a value missing in real data), an override that
    could not fill is an error (the save check should have stopped it)."""
    for note in notes:
        level = logging.WARNING if note.kind == "fallback" else logging.ERROR
        logger.log(
            level,
            "email_line_%s",
            note.kind,
            extra={
                "email": note.email,
                "variant": note.variant,
                "line": note.line,
                "value": note.value,
            },
        )


class NullNotifier:
    """Records the intent and delivers nothing. The default.

    **Not a fake and not a no-op.** It logs what would have been sent, so the
    outbox can be drained end to end against a real database with the sends
    visible in the log — and so the absence of a provider is a line somebody can
    read rather than silence.

    It resolves no template, deliberately. Requiring one would make local
    development need a configured provider to exercise a path that sends
    nothing.
    """

    def send(
        self,
        *,
        notification: Notification,
        channel: Channel,
        to: str,
        context: MessageContext,
        idempotency_key: str,
    ) -> None:
        # Never the address: it is personal data, and the log outlives it.
        del to, context, idempotency_key
        logger.info(
            "notification not sent (no provider configured): %s over %s",
            notification,
            channel,
        )


class LoopsNotifier:
    """Transactional email through Loops (ADR 0025).

    **The outbox row's id is the idempotency key**, and Loops accepts one. That
    is what makes a retry after a timeout safe: the row exists exactly once per
    message per recipient, so replaying it replays the provider's answer rather
    than sending a second copy — which is the failure an outbox would otherwise
    be blamed for.

    **``addToAudience`` stays false, and it is not a default worth trusting to
    silence.** Setting it true would turn every transactional recipient into a
    Loops *contact*, and the free tier's cap is a thousand against roughly
    twelve hundred migrated users — so one flag would move the account onto a
    paid plan and quietly change what "transactional-only" means for
    unsubscribe handling.
    """

    def __init__(self, api_key: str, client: httpx.Client | None = None) -> None:
        self._settings: Settings | None = None
        # **An empty static map by default, which refuses rather than sends.**
        # It declares no variables for any template, and `build_variables`
        # treats an empty declaration as *unpublished* rather than *needs none*
        # — so an adapter nobody wired discovery into produces failed rows
        # naming the problem, never blank emails.
        self._templates: TemplateVariables = StaticTemplates()
        # Shared (#370); the key travels on each request instead.
        self._client = client or shared(TIMEOUT)
        self._auth = {"Authorization": f"Bearer {api_key}"}

    def with_templates(self, templates: TemplateVariables) -> LoopsNotifier:
        """Wire what tells this adapter which merge fields each template wants.

        Separate from `with_settings` because they answer different questions —
        that one supplies *which* template, this one *what it declares* — and
        because a deployment may pin the declarations while still reading the
        ids from configuration.
        """
        self._templates = templates
        return self

    def with_settings(self, settings: Settings) -> LoopsNotifier:
        """Bind the template map. Separate from construction because the key and
        the map arrive from the same place but are needed at different moments —
        the client once, the map per send."""
        self._settings = settings
        return self

    def send(
        self,
        *,
        notification: Notification,
        channel: Channel,
        to: str,
        context: MessageContext,
        idempotency_key: str,
    ) -> None:
        template = _routed(self._settings, LOOPS, notification, channel)
        variables = _variables(self._templates, template, context)
        if self._settings is not None and self._settings.email_bcc.get(str(notification)):
            # Loops' API takes no BCC: a Loops template carries its own.
            logger.warning("EMAIL_BCC is ignored for %s: it is sent through Loops", notification)

        try:
            response = self._client.post(
                LOOPS_API,
                headers=self._auth | {"Idempotency-Key": idempotency_key},
                json={
                    "email": to,
                    "transactionalId": template,
                    # See the class docstring: true would make every recipient a
                    # contact and move the account onto a paid plan.
                    "addToAudience": False,
                    "dataVariables": escaped_variables(variables),
                },
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            # Raised rather than swallowed: the drain records the failure and
            # retries, and a send that silently did nothing would leave the row
            # marked sent with nobody told.
            raise DeliveryError(f"loops refused {notification}: {exc}") from exc


class EmailitNotifier:
    """Transactional email through Emailit's ``POST /emails`` with a template
    (https://emailit.com/docs/api-reference/emails/send).

    **The outbox row's id is the idempotency key**, as for Loops: Emailit takes
    an ``Idempotency-Key`` header and answers a repeat within 24 hours with the
    first response instead of sending again. The drain's five hourly attempts
    all fall inside that window. A 429 (two sends a second) is waited out here,
    which that key makes safe; any other refusal fails the row for the sweep.

    **Tracking is off** (no open pixel, no rewritten links), and the sender is
    the template's own ``from``. ``EMAIL_BCC`` adds a BCC per message.
    """

    def __init__(
        self,
        api: EmailitApi,
        templates: EmailitTemplates | None = None,
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._api = api
        self._templates = templates or EmailitTemplates(api)
        self._settings: Settings | None = None
        # Injected so a 429 test asserts the wait without spending it.
        self._sleep = sleep

    def with_settings(self, settings: Settings) -> EmailitNotifier:
        """Bind the template and BCC maps."""
        self._settings = settings
        return self

    def send(
        self,
        *,
        notification: Notification,
        channel: Channel,
        to: str,
        context: MessageContext,
        idempotency_key: str,
    ) -> None:
        template = _routed(self._settings, EMAILIT, notification, channel)
        try:
            found = self._templates.template(template)
            variables = _variables(self._templates, template, context)
            if not found.sender:
                raise DeliveryError(f"the emailit template for {notification} has no from address")
            payload: dict[str, Any] = {
                "from": found.sender,
                "to": to,
                "template": template,
                "variables": escaped_variables(variables, line_breaks=True),
                "tracking": False,
            }
            if bcc := _bcc(self._settings, notification):
                # Emailit takes a list (Send an email: ``bcc`` string or string[]).
                payload["bcc"] = bcc
            self._api.send(
                "POST",
                "/emails",
                payload,
                headers={"Idempotency-Key": idempotency_key},
                attempt=lambda call: send_with_backoff(call, self._sleep),
            )
        except EmailitError as exc:
            # Raised rather than swallowed, as for Loops: the drain records it.
            raise DeliveryError(f"emailit refused {notification}: {exc}") from None


class EmailNotifier:
    """Each email through the sender its template value names (ADR 0025).

    **A sender with no key fails the message, naming the key.** It is never
    sent through the other sender and never marked sent unsent: a row routed to
    Emailit in an environment with only Loops configured is a failed row that
    says ``EMAILIT_API_KEY is not set``.

    **Outside production, a recipient ``reaches`` refuses is skipped**
    (decision 378): both senders are shared with production, so nothing is
    sent and the row is done, as `NullNotifier` leaves it.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        loops: LoopsNotifier | None = None,
        emailit: EmailitNotifier | None = None,
        reaches: Reach | None = None,
    ) -> None:
        self._settings = settings
        self._reaches = reaches
        self._senders: dict[str, LoopsNotifier | EmailitNotifier | None] = {
            LOOPS: loops,
            EMAILIT: emailit,
        }

    def send(
        self,
        *,
        notification: Notification,
        channel: Channel,
        to: str,
        context: MessageContext,
        idempotency_key: str,
    ) -> None:
        if channel is not Channel.EMAIL:
            raise DeliveryError(f"the email notifier carries email, not {channel}")
        provider = template_route(self._settings, notification, channel).provider
        sender = self._senders.get(provider)
        if sender is None:
            key = PROVIDER_KEYS.get(provider, f"a {provider} sender")
            raise DeliveryError(f"{notification} is routed to {provider} but {key} is not set")
        if withheld(self._reaches, to, provider, str(notification)):
            return
        sender.send(
            notification=notification,
            channel=channel,
            to=to,
            context=context,
            idempotency_key=idempotency_key,
        )


class ZernioNotifier:
    """WhatsApp through Zernio, and it is not built either.

    **Conversation-centric, not recipient-centric**, which is the one thing
    about this provider that will shape the adapter rather than sit inside it. A
    business-initiated send creates or reuses a conversation
    (``POST /v1/inbox/conversations`` with the recipient's number); a free-form
    reply goes into an existing one. The ``conversationId`` is stable per
    participant and the provider's own documentation says to store it alongside
    contact records — so wiring this needs a column, not just a client.

    **Every message this platform sends is business-initiated**, and therefore
    outside the 24-hour customer-service window, so every one of them must be a
    template Meta has approved. That approval is a lead time nobody here
    controls.

    It can reach nobody today regardless: the three ``phone_*`` columns are
    deferred, so no user has a number.
    """

    def __init__(self, settings: Settings, client: Any = None) -> None:
        self._settings = settings
        self._client = client

    def send(
        self,
        *,
        notification: Notification,
        channel: Channel,
        to: str,
        context: MessageContext,
        idempotency_key: str,
    ) -> None:
        del to, context, idempotency_key
        template_for(self._settings, notification, channel)
        raise NotImplementedError(
            "the Zernio adapter is not built — it needs the phone_* columns, an "
            "approved template per message, and the Facebook Business account resolved"
        )


class ProviderTemplates:
    """What a routed template declares, asked of the sender that holds it."""

    def __init__(self, by_provider: Mapping[str, TemplateVariables]) -> None:
        self._by_provider = by_provider

    def declared(self, route: TemplateRoute) -> frozenset[str]:
        """Nothing for a sender with no key: no send would use the template."""
        templates = self._by_provider.get(route.provider)
        return frozenset() if templates is None else templates.declared(route.id)


def _loops_key(settings: Settings) -> str | None:
    key = settings.loops_api_key
    return None if key is None else key.get_secret_value()


def template_variables(settings: Settings) -> ProviderTemplates | None:
    """What each template declares, or ``None`` with no sender configured. The
    admin Emails pages read it to tell a shared template from an old one."""
    found: dict[str, TemplateVariables] = {}
    if (key := _loops_key(settings)) is not None:
        found[LOOPS] = LoopsTemplates(key)
    if (api := emailit_api(settings)) is not None:
        found[EMAILIT] = EmailitTemplates(api)
    return ProviderTemplates(found) if found else None


def live_notifier(settings: Settings) -> EmailNotifier | None:
    """The notifier for sending **now**, or ``None`` with no sender configured.

    The immediate senders (a request's own email, the reminder callback) use
    this: with no sender they leave the row pending for the sweep, rather than
    passing it to a `NullNotifier` that marks it sent and spends its attempts.
    """
    key, api = _loops_key(settings), emailit_api(settings)
    if key is None and api is None:
        return None
    loops = (
        None
        if key is None
        else LoopsNotifier(key).with_settings(settings).with_templates(LoopsTemplates(key))
    )
    emailit = None if api is None else EmailitNotifier(api).with_settings(settings)
    return EmailNotifier(settings, loops=loops, emailit=emailit, reaches=recipient_guard(settings))


def notifier_for(settings: Settings) -> EmailNotifier | NullNotifier:
    """The notifier the scheduled sweep sends through: the live one, or a
    `NullNotifier` that records what it would have sent. The one place either
    is built."""
    return live_notifier(settings) or NullNotifier()


def site_requests_gaps(settings: Settings) -> list[str]:
    """Why the public site's forms, switched on, would reach nobody (PRD 36);
    empty when off or ready. Checked by the web app at start-up in every
    environment: a form answers ``202`` whatever happens to its email, so
    nothing else would say."""
    if not settings.site_requests_enabled:
        return []
    gaps = unset_names(settings, tuple(INBOX_SETTINGS.values()))
    template = template_gap(settings, Notification.SITE_REQUEST_RECEIVED)
    return gaps if template is None else [*gaps, template]


def email_bcc_gaps(settings: Settings) -> list[str]:
    """Each ``EMAIL_BCC`` key that is not a staff-only email, as the operator
    reads it; empty when every one is. Checked by the web app at start-up in
    every environment: a BCC on a member's email copies the team on their mail.

    **Outside production, each BCC address must be listed** once Emailit has a
    key (decision 378): a BCC rides on a listed recipient's email, so it is the
    one address `recipient_guard` never sees.
    """
    allowed = {str(email) for email in READ_BY_ADMINS}
    gaps = [
        f"{env_key('email_bcc')} names {key!r}, which is not an email only staff receive "
        f"(allowed: {', '.join(sorted(allowed))})"
        for key in settings.email_bcc
        if key not in allowed
    ]
    reaches = recipient_guard(settings)
    if reaches is not None and emailit_api(settings) is not None:
        gaps += [
            f"{env_key('email_bcc')} {key!r} copies an address not in "
            f"{env_key('nonprod_allowed_recipients')}, outside production"
            for key, value in settings.email_bcc.items()
            if not all(reaches(address) for address in _bcc_addresses(value))
        ]
    return gaps


def _bcc_addresses(value: str) -> list[str]:
    """An ``EMAIL_BCC`` value's addresses: comma-separated, blanks dropped."""
    return [part.strip() for part in value.split(",") if part.strip()]


def _bcc(settings: Settings | None, notification: Notification) -> list[str]:
    """The addresses ``EMAIL_BCC`` copies on this email, or a refusal for one
    a member receives (the start-up check should have stopped it)."""
    value = settings.email_bcc.get(str(notification), "") if settings else ""
    addresses = _bcc_addresses(value)
    if addresses and notification not in READ_BY_ADMINS:
        raise DeliveryError(f"EMAIL_BCC on {notification}, which a member receives")
    return addresses
