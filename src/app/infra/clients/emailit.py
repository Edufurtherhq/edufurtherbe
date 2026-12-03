"""Emailit's v2 API, as every Emailit adapter talks to it: the key, the base URL,
the shared client and how a refusal becomes ours. Audiences (`emailit_audiences`),
template discovery (`templates.EmailitTemplates`) and transactional sends
(`notifications.EmailitNotifier`) all go through `EmailitApi`.

**Errors name the status or the error's type only**: never the address, the
body or the key, because the message reaches logs and failed outbox rows.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx

from app.core.config import EMAILIT_API, Settings
from app.core.errors import UpstreamError
from app.infra.http.client import shared

__all__ = ["TIMEOUT", "EmailitApi", "EmailitError", "emailit_api"]

TIMEOUT = httpx.Timeout(15.0)


class EmailitError(UpstreamError):
    """Emailit refused, or was unreachable. Names the status or the error's type
    only: never the address, the body or the key. ``status`` is Emailit's answer
    when it refused (``None``: unreachable or unreadable), so a caller can tell
    a contact it does not hold (`404`) from a refusal worth retrying."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class EmailitApi:
    """One Emailit workspace. The key travels on each request, never on the
    shared client (#370)."""

    def __init__(self, api_key: str, base: str, client: httpx.Client | None = None) -> None:
        self.client = client or shared(TIMEOUT)
        self.auth = {"Authorization": f"Bearer {api_key}"}
        self.base = base.rstrip("/")

    def __repr__(self) -> str:
        return f"EmailitApi(base={self.base!r})"

    def raw(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """One request, whatever it answers. A transport failure still raises."""
        return self.client.request(
            method, f"{self.base}{path}", headers=self.auth | (headers or {}), json=payload
        )

    def send(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        allow: tuple[int, ...] = (),
        headers: dict[str, str] | None = None,
        attempt: Callable[[Callable[[], httpx.Response]], httpx.Response] | None = None,
    ) -> httpx.Response:
        """One request; a status of 400 or above not in ``allow`` raises.

        ``attempt`` wraps the call, for a caller that retries (a 429 on a send).
        """

        def call() -> httpx.Response:
            return self.raw(method, path, payload, headers)

        try:
            response = attempt(call) if attempt else call()
        except httpx.HTTPError as exc:
            raise EmailitError(f"emailit {method} failed: {type(exc).__name__}") from None
        if response.status_code >= httpx.codes.BAD_REQUEST and response.status_code not in allow:
            raise EmailitError(
                f"emailit {method} failed with {response.status_code}",
                status=response.status_code,
            )
        return response

    @staticmethod
    def json(response: httpx.Response) -> dict[str, Any]:
        """The body as an object, or `EmailitError`."""
        try:
            parsed = response.json()
        except ValueError:
            raise EmailitError(f"emailit answered {response.status_code} without JSON") from None
        if not isinstance(parsed, dict):
            raise EmailitError(f"emailit answered {response.status_code} with an unexpected shape")
        return parsed


def emailit_api(settings: Settings) -> EmailitApi | None:
    """The workspace ``settings`` name, or ``None`` with no key. The one place
    the key and base URL are read."""
    key = settings.emailit_api_key
    if key is None or not key.get_secret_value().strip():
        return None
    return EmailitApi(key.get_secret_value(), settings.emailit_api_base or EMAILIT_API)
