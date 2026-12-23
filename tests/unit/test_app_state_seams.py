"""What `app.state` carries wins over what the settings would build.

Chosen by presence, never by truth: a fake whose `len` is zero is still the one
the test wired, and falling back to the real client would call a vendor.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from tests.unit.helpers.app_state import request_with

from app.api.deps import calendar, core, files
from app.core.config import Settings
from app.core.errors import ConfigurationError
from app.infra.clients.web_push import sender_for
from app.infra.storage.supabase import image_storage_for

SRC = Path(__file__).resolve().parents[2] / "src"


class EmptyFake:
    """A double that is falsy, as one with an empty `__len__` is."""

    def __len__(self) -> int:
        return 0


def test_a_falsy_fake_is_used_not_replaced_by_the_real_client() -> None:
    fake = EmptyFake()

    assert calendar._token_exchange(request_with(calendar_exchange=fake)) is fake
    assert core._session_factory(request_with(session_factory=fake)) is fake
    state = SimpleNamespace(web_push=fake)
    assert sender_for(state, Settings(_env_file=None)) is cast(Any, fake)


def test_an_absent_or_none_seam_falls_back() -> None:
    real = calendar._token_exchange(request_with())

    assert real is not None
    assert calendar._token_exchange(request_with(calendar_exchange=None)) is real


def test_no_seam_falls_back_on_truth() -> None:
    by_truth = re.compile(r"getattr\([^()]*state, \"\w+\", None\)\s+or\b")
    assert by_truth.search('getattr(request.app.state, "x", None) or build()')
    offenders = [
        path.relative_to(SRC).as_posix()
        for path in sorted(SRC.rglob("*.py"))
        if by_truth.search(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []


@pytest.mark.parametrize("build", [core.get_storage, files._process_storage])
def test_unconfigured_storage_closes_the_client_it_opened(
    monkeypatch: pytest.MonkeyPatch, build: Any
) -> None:
    """The refusal is not cached, so an open client would leak on every request."""
    opened: list[httpx.Client] = []

    class Recorded(httpx.Client):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            opened.append(self)

    monkeypatch.setattr(httpx, "Client", Recorded)
    for module in (core, files):
        monkeypatch.setattr(module, "get_settings", lambda: Settings(_env_file=None), raising=False)

    with pytest.raises(ConfigurationError):
        build.__wrapped__()

    assert [client.is_closed for client in opened] == [True]


@pytest.mark.parametrize("unset", [{"supabase_url": ""}, {"supabase_service_role_key": ""}])
def test_a_blank_supabase_setting_is_unconfigured_storage(unset: dict[str, str]) -> None:
    """Blank is how a new variable starts; a bucket built on it only fails later."""
    named = {"supabase_url": "https://x.supabase.co", "supabase_service_role_key": "k"}
    with httpx.Client() as client:
        whole = Settings(_env_file=None, **named)  # type: ignore[arg-type]
        blank = Settings(_env_file=None, **(named | unset))  # type: ignore[arg-type]

        assert image_storage_for(whole, client) is not None
        assert image_storage_for(blank, client) is None
