"""The mentor's thank-you reveal: its rules and its settings (decision 373)."""

from __future__ import annotations

import datetime as dt
import re

import pytest

from app.core.config import Settings, production_gaps
from app.domain.seen_items import KEY_PATTERN
from app.domain.thank_you_reveal import (
    REVEAL_CAMPAIGN,
    REVEAL_NOTICE_KEY,
    REVEAL_PLAYBACK_LIFETIME,
)
from app.domain.thank_you_videos import DEFAULT_CAMPAIGN
from app.infra.clients.video_host import MAX_PLAYBACK_LIFETIME


def test_the_notice_key_is_a_valid_seen_item_for_this_years_campaign() -> None:
    assert REVEAL_NOTICE_KEY == "thank-you:2026"
    assert re.fullmatch(KEY_PATTERN, REVEAL_NOTICE_KEY)
    assert REVEAL_CAMPAIGN == DEFAULT_CAMPAIGN == "thank-you-2026"


def test_a_playback_token_outlasts_a_clip_and_never_the_hosts_cap() -> None:
    assert dt.timedelta(hours=2) == REVEAL_PLAYBACK_LIFETIME
    assert REVEAL_PLAYBACK_LIFETIME <= MAX_PLAYBACK_LIFETIME


def test_the_reveal_ships_off_with_no_team_video() -> None:
    settings = Settings(_env_file=None)

    assert settings.thank_you_reveal_enabled is False
    assert settings.thank_you_team_playback_id is None


@pytest.mark.parametrize("blank", ["", "   "], ids=["empty", "spaces"])
def test_a_blank_team_video_is_unset(blank: str) -> None:
    settings = Settings(_env_file=None, thank_you_team_playback_id=blank)

    assert settings.thank_you_team_playback_id is None


def _gaps(**values: object) -> list[str]:
    return [gap for gap in production_gaps(Settings(_env_file=None, **values)) if "THANK" in gap]


def test_production_never_needs_the_team_video() -> None:
    """Optional since the owner's 2026-12-20 call: clips play without it."""
    assert _gaps() == []
    assert _gaps(thank_you_reveal_enabled=True) == []
    assert _gaps(thank_you_reveal_enabled=True, thank_you_team_playback_id="team-1") == []


def test_production_needs_the_video_host_while_the_reveal_is_on() -> None:
    def mux_gaps(**values: object) -> list[str]:
        return [g for g in production_gaps(Settings(_env_file=None, **values)) if "MUX" in g]

    assert mux_gaps() == []
    assert mux_gaps(thank_you_reveal_enabled=True) == ["MUX_TOKEN_ID is not set"]
