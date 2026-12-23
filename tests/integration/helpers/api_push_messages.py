"""What `test_api_push_messages.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass, field
from typing import Any

import httpx
from pydantic import SecretStr
from tests.integration.helpers.api_message_emails import (
    APP,
    BASE,
    SIGNING_KEY,
)
from tests.unit.helpers.push_config import SUBJECT, vapid_pair

from app.infra.clients.web_push import PushOutcome, PushTarget


@dataclass
class FakePush:
    """The push services: what each browser was sent, and what it answers."""

    sent: list[tuple[str, dict[str, Any], dt.timedelta, str]] = field(default_factory=list)
    answers: dict[str, PushOutcome] = field(default_factory=dict)

    def send(
        self, target: PushTarget, payload: bytes, *, ttl: dt.timedelta, urgency: str
    ) -> PushOutcome:
        self.sent.append((target.endpoint, json.loads(payload), ttl, urgency))
        return self.answers.get(target.endpoint, PushOutcome.DELIVERED)


def _configure(api_client: httpx.AsyncClient, *, push: bool) -> Any:
    app = api_client._transport.app  # type: ignore[attr-defined]
    public, private = vapid_pair()
    update: dict[str, Any] = {
        "public_base_url": BASE,
        "app_base_url": APP,
        "qstash_current_signing_key": SecretStr(SIGNING_KEY),
    }
    # Off clears all three, so a world switched off later never reaches the
    # real sender (and the network) through settings it kept.
    update |= (
        {
            "vapid_public_key": public,
            "vapid_private_key": SecretStr(private),
            "vapid_subject": SUBJECT,
        }
        if push
        else {"vapid_public_key": None, "vapid_private_key": None, "vapid_subject": None}
    )
    app.state.settings = app.state.settings.model_copy(update=update)
    return app
