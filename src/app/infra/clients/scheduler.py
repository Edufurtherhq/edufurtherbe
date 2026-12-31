"""Asking to be called back at a time, and proving the caller was us.

QStash owns application-runtime scheduling (ADR 0028): recurring jobs use its
Schedules API, while this adapter publishes precise per-message callbacks. Both
arrive over signed HTTP and use the same rotating signing-key model.

**QStash rather than a host primitive.** Railway is the current host and QStash
is vendor-neutral HTTP, so the application entrypoint remains portable.

**Nothing is ever cancelled**, which is the design that makes this safe. A
scheduled callback for a session that has since been answered simply does
nothing when it arrives — see the callback route. The alternative makes four
transitions responsible for unscheduling, and the bug is the message that fires
for a request answered through the one path somebody forgot.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import logging
from typing import Any, Protocol

import httpx
import jwt

from app.core.config import Settings
from app.core.errors import AppError
from app.domain.idempotency import request_fingerprint
from app.infra.http.client import shared
from app.infra.http.upstream import trim_origin, why

__all__ = [
    "NullScheduler",
    "QStashScheduler",
    "SchedulerError",
    "UntrustedCallbackError",
    "verify_callback",
]

logger = logging.getLogger(__name__)

#: Long enough for a slow third party, short enough that scheduling cannot hold
#: a booking open. A reminder that fails to schedule is recoverable; a booking
#: that hangs on one is not.
TIMEOUT = httpx.Timeout(15.0)

#: QStash signs with HS256, the same algorithm `SupabaseTokenVerifier` already
#: handles for the symmetric case — so this is a second instance of a pattern
#: rather than a new one.
ALGORITHM = "HS256"


class SchedulerError(AppError):
    """A callback could not be scheduled."""


class UntrustedCallbackError(AppError):
    """A request claiming to be a scheduled callback was not one.

    Its own type rather than an authentication error, because the two are not
    the same failure: `AuthenticationError` means a *person's* token did not
    check out, and this means a request arrived at a public endpoint carrying a
    signature we did not issue.
    """


class SchedulerPort(Protocol):
    """What booking and reminders need of a scheduler. `QStashScheduler` and
    `NullScheduler` both satisfy it, held to it through `scheduler_for`."""

    def schedule(self, *, url: str, body: dict[str, Any], at: dt.datetime) -> None: ...


class NullScheduler:
    """Schedules nothing and says so. The default.

    Not a fake: it is the state of a deployment with no QStash token, where
    reminders simply do not fire. Booking still works, the deadline still
    passes, and the hourly expiry sweep still frees the slot, though up to an
    hour after the deadline rather than at it (decision 245) — the mentor is
    just never nudged.
    """

    def schedule(self, *, url: str, body: dict[str, Any], at: dt.datetime) -> None:
        # `url` is named and unused on purpose: the signature is the contract
        # the caller is written against, and trimming it to what a null
        # implementation touches would make the real scheduler's arrival a
        # signature change at the call site.
        del url
        logger.info("no scheduler configured; not scheduling %s for %s", body, at.isoformat())


class QStashScheduler:
    """Publishes a callback to fire at an instant.

    **`Upstash-Not-Before` rather than a delay**, because a delay is computed
    from *now* and would drift by however long the request took to reach QStash.
    An instant is the thing the product actually specifies — twelve hours before
    a deadline — and it survives a retry of the publish itself.
    """

    def __init__(self, token: str, origin: str, client: httpx.Client | None = None) -> None:
        """``origin`` is the QStash origin, and it is region-scoped.

        Passed in rather than a module constant, because the host is
        configuration: `qstash.upstash.io` is `eu-central-1`, not a global
        endpoint, and a token from another region answers it with `404`.

        Named ``origin`` rather than ``url``, unlike an earlier version: this
        class also has a ``url`` on :meth:`schedule`, and that one means the
        callback destination — a different value entirely. One class with two
        parameters sharing a name for different things is the kind of mistake a
        future edit makes without noticing, not this one.
        """
        self._publish = f"{trim_origin(origin)}/v2/publish"
        # Shared (#370); the token travels on each request instead.
        self._client = client or shared(TIMEOUT)
        self._auth = {"Authorization": f"Bearer {token}"}

    def schedule(self, *, url: str, body: dict[str, Any], at: dt.datetime) -> None:
        """Ask to be called at ``url`` with ``body``, not before ``at``.

        A time already past is published anyway rather than refused: QStash
        delivers it immediately, which is the right answer for a reminder whose
        moment arrived while the booking was being written.

        **Safe to repeat for ten minutes**: QStash drops a message whose
        deduplication id it saw in that time, and the id is the callback itself
        (address, body and time), so a retry after a lost answer is not a second
        one. A caller that means to ask again needs another second.
        """
        not_before = str(int(at.timestamp()))
        try:
            response = self._client.post(
                f"{self._publish}/{url}",
                json=body,
                headers=self._auth
                | {
                    "Upstash-Not-Before": not_before,
                    "Upstash-Deduplication-Id": request_fingerprint(
                        url, {"body": body, "not_before": not_before}
                    ),
                },
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            # QStash names a wrong region in the body and `httpx` shows only the
            # status line. One helper, shared with the reconciler, because two
            # copies of this is what non-negotiable #8 is about.
            raise SchedulerError(
                f"qstash refused a callback for {at.isoformat()}: {why(exc)}"
            ) from exc


def verify_callback(*, token: str, body: bytes, url: str, signing_keys: tuple[str, ...]) -> None:
    """Prove a callback came from QStash, or raise.

    **Two checks, and the second is the one that matters.** A valid signature
    says QStash issued *a* token; the body hash says it issued one for *this
    payload*. Without the hash an attacker who observed one callback could
    replay its signature against any body they liked — and the endpoint writes
    to the outbox, so that is a message-sending primitive.

    **Two keys, because QStash rotates them.** The current one is tried first
    and the next one after, so a rotation does not drop callbacks in the window
    where both are live. A deployment configuring only one passes a
    single-element tuple.

    ``sub`` is checked against the URL we expect, so a token minted for a
    different endpoint of ours cannot be replayed at this one.
    """
    expected = base64.urlsafe_b64encode(hashlib.sha256(body).digest()).decode().rstrip("=")

    for key in signing_keys:
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=[ALGORITHM],
                issuer="Upstash",
                options={"require": ["exp", "nbf", "iss", "sub"]},
            )
        except jwt.PyJWTError:
            continue

        if str(claims.get("sub", "")).rstrip("/") != url.rstrip("/"):
            raise UntrustedCallbackError("this callback was signed for a different endpoint")
        # QStash pads its hash; ours is stripped, so compare on the stripped form
        # rather than requiring the two to agree on padding.
        if str(claims.get("body", "")).rstrip("=") != expected:
            raise UntrustedCallbackError("the callback body does not match its signature")
        return

    raise UntrustedCallbackError("no configured signing key verifies this callback")


def callback_destination(public_base_url: str | None, path: str) -> str | None:
    """``path`` on this service's public origin, or ``None`` when there is none.

    The one builder of a QStash destination: the scheduler publishes to it and
    the verifier expects it as the token's `sub`, so both must build the same
    string. Used by the API and by operator scripts alike."""
    return f"{public_base_url.rstrip('/')}{path}" if public_base_url else None


def scheduler_for(settings: Settings) -> SchedulerPort:
    """QStash when a token is set, otherwise `NullScheduler`. The one place
    either is chosen."""
    token = settings.qstash_token
    if not token:
        return NullScheduler()
    return QStashScheduler(token.get_secret_value(), settings.qstash_url)
