"""What `test_api_thank_you_videos.py` shares with other test modules."""

from __future__ import annotations

import time
from typing import Any

import httpx
from tests.integration.thank_you_fakes import (  # noqa: F401 - wired_fixture is a fixture
    APP,
    Invite,
    Mux,
    Wired,
    an_invite,
    mux_host,
    row,
    wired_fixture,
)
from tests.unit.helpers.video_host import ready_body, sign

WEBHOOK = "/api/v1/callbacks/mux"


CONSENT = {"consent": True, "consent_version": "2026-12-v1"}


def page(token: str) -> str:
    return f"/api/v1/thank-you-videos/invites/{token}"


def upload(token: str) -> str:
    return f"{page(token)}/upload"


def delivery(body: bytes) -> dict[str, str]:
    return {
        "Mux-Signature": sign(body, timestamp=int(time.time())),
        "Content-Type": "application/json",
    }


def ready(invite: Invite | None, upload_id: str, asset: str, **data: Any) -> bytes:
    """Mux's ``video.asset.ready``, labelled for ``invite`` (``None``: unlabelled)."""
    if invite is not None:
        data.setdefault("passthrough", f"ty-invite:{invite.id}")
    return ready_body(upload_id=upload_id, id=asset, **data)


async def send(wired: Wired, body: bytes) -> httpx.Response:
    return await wired.client.post(WEBHOOK, content=body, headers=delivery(body))
