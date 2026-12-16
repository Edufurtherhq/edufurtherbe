"""The member sync ships off, and on it refuses to start without this
environment's two audiences (decision 377)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import SecretStr

from app.core.config import Settings, member_sync_gaps, production_gaps
from app.core.errors import ConfigurationError
from app.domain.member_sync import MemberAudiences
from app.infra.db.member_sync import member_audiences
from app.main import create_app

READY: dict[str, Any] = {
    "emailit_api_key": SecretStr("secret_test-emailit-key"),
    "emailit_member_audience_complete_id": "aud_done",
    "emailit_member_audience_incomplete_id": "aud_todo",
}
ON: dict[str, Any] = {**READY, "emailit_member_sync_enabled": True}


def settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)


def test_the_sync_ships_off_and_off_needs_nothing() -> None:
    off = settings()

    assert off.emailit_member_sync_enabled is False
    assert member_sync_gaps(off) == []
    assert member_audiences(off) is None
    assert member_audiences(settings(**READY)) is None


def test_on_it_needs_the_key_and_both_audiences() -> None:
    assert member_sync_gaps(settings(emailit_member_sync_enabled=True)) == [
        "EMAILIT_API_KEY is not set",
        "EMAILIT_MEMBER_AUDIENCE_COMPLETE_ID is not set",
        "EMAILIT_MEMBER_AUDIENCE_INCOMPLETE_ID is not set",
    ]


def test_lifecycle_tags_need_the_unsubscribe_webhook() -> None:
    """Decision 381: no series may start before one unsubscribe stops them all."""
    launch = {"emailit_lifecycle_from": "2027-01-05T00:00:00+01:00"}

    assert member_sync_gaps(settings(**ON, **launch)) == ["EMAILIT_WEBHOOK_SECRET is not set"]
    assert (
        member_sync_gaps(settings(**ON, **launch, emailit_webhook_secret=SecretStr("whsec_test")))
        == []
    )


def test_on_and_configured_it_names_this_environments_audiences() -> None:
    ready = settings(emailit_member_sync_enabled=True, **READY)

    assert member_sync_gaps(ready) == []
    assert member_audiences(ready) == MemberAudiences(complete="aud_done", incomplete="aud_todo")


def test_one_audience_for_both_is_refused() -> None:
    same = settings(
        emailit_member_sync_enabled=True,
        **READY | {"emailit_member_audience_incomplete_id": "aud_done"},
    )

    assert member_sync_gaps(same) == [
        "EMAILIT_MEMBER_AUDIENCE_COMPLETE_ID and EMAILIT_MEMBER_AUDIENCE_INCOMPLETE_ID "
        "are the same audience"
    ]
    assert member_audiences(same) is None


@pytest.mark.parametrize("blank", ["", "  "])
def test_a_blank_audience_is_unset(blank: str) -> None:
    assert (
        settings(emailit_member_audience_complete_id=blank).emailit_member_audience_complete_id
        is None
    )


def test_production_names_the_missing_audiences_only_while_on() -> None:
    def gaps(**values: Any) -> list[str]:
        return [g for g in production_gaps(settings(**values)) if "MEMBER_AUDIENCE" in g]

    assert gaps() == []
    assert gaps(emailit_member_sync_enabled=True) == [
        "EMAILIT_MEMBER_AUDIENCE_COMPLETE_ID is not set",
        "EMAILIT_MEMBER_AUDIENCE_INCOMPLETE_ID is not set",
    ]
    assert gaps(emailit_member_sync_enabled=True, **READY) == []


def test_the_app_refuses_to_start_on_but_unconfigured() -> None:
    with pytest.raises(ConfigurationError, match="EMAILIT_MEMBER_SYNC_ENABLED is on but"):
        create_app(settings(environment="ci", emailit_member_sync_enabled=True))


def test_the_app_starts_on_and_configured() -> None:
    assert create_app(settings(environment="ci", emailit_member_sync_enabled=True, **READY))
