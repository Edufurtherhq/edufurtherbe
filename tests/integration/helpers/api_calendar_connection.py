"""What `test_api_calendar_connection.py` shares with other test modules."""

from __future__ import annotations

from typing import Any

import httpx
from cryptography.fernet import Fernet

from app.core.config import Settings

CALLBACK = "/api/v1/callbacks/google/calendar"


KEY = Fernet.generate_key().decode()


REFRESH_TOKEN = "not-ciphertext-and-not-a-real-token"  # noqa: S105


def configured(**overrides: Any) -> Settings:
    """Settings with the calendar connection switched on."""
    values: dict[str, Any] = {
        "google_calendar_client_id": "cid.apps.googleusercontent.com",
        "google_calendar_client_secret": "gcs-secret",
        "calendar_token_key": KEY,
        "public_base_url": "https://api.example.test",
    }
    return Settings(_env_file=None, **(values | overrides))


class FakeExchange:
    """Stands in for the call to Google, and records what it was asked."""

    def __init__(self, tokens: dict[str, Any] | None = None) -> None:
        self.tokens = tokens if tokens is not None else {"refresh_token": REFRESH_TOKEN}
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return self.tokens


def wire(
    client: httpx.AsyncClient,
    *,
    settings: Settings,
    exchange: Any = None,
    naming: Any = None,
) -> FakeExchange:
    """Put the settings and the fakes on `app.state`, as main.py would.

    **`naming` is left unset by most tests on purpose.** The default
    `FakeExchange` returns no `access_token`, and the dependency makes no
    userinfo call without one — so a test that does not care about the account's
    name reaches no network, and that is asserted rather than assumed by
    `test_no_access_token_means_no_call_to_google`.
    """
    app = client._transport.app  # type: ignore[attr-defined]
    app.state.settings = settings
    fake = exchange if exchange is not None else FakeExchange()
    app.state.calendar_exchange = fake
    if naming is not None:
        app.state.calendar_account_email = naming
    return fake
