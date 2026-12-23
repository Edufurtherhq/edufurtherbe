"""What `test_api_session_reminders.py` shares with other test modules."""

from __future__ import annotations

import httpx
from tests.integration.scheduler_fakes import FakeScheduler

from app.core.config import Settings


def wire(client: httpx.AsyncClient) -> FakeScheduler:
    """A scheduler on `app.state`, the way a composition root would put one."""
    publisher = FakeScheduler()
    app = client._transport.app  # type: ignore[attr-defined]
    app.state.scheduler = publisher
    app.state.settings = Settings(_env_file=None, public_base_url="https://api.example.test")
    return publisher
