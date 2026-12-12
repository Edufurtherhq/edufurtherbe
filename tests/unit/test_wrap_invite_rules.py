"""The Platform wrap invitation's rules (decision 379)."""

from __future__ import annotations

from typing import Any

import pytest

from app.domain.enums import WrapKind, WrapStatus
from app.domain.wraps import WrapRuleError, check_invite, effective_flags, invite_path

ON = effective_flags({"entry_email": True})


def allowed(
    *,
    kind: WrapKind = WrapKind.PLATFORM,
    status: WrapStatus = WrapStatus.LIVE,
    flags: dict[str, Any] = ON,
    switched_on: bool = True,
    allow_preview: bool = False,
    production: bool = True,
) -> bool:
    try:
        check_invite(
            kind,
            status,
            flags,
            switched_on=switched_on,
            allow_preview=allow_preview,
            production=production,
        )
    except WrapRuleError:
        return False
    return True


def test_a_live_platform_edition_with_its_email_on_may_invite() -> None:
    assert allowed()


def test_the_email_switch_starts_off() -> None:
    assert not allowed(flags=effective_flags({}))


@pytest.mark.parametrize("name", ["enabled", "platform_wrap", "entry_email"])
def test_any_edition_switch_off_refuses(name: str) -> None:
    assert not allowed(flags={**ON, name: False})


def test_the_setting_off_refuses() -> None:
    assert not allowed(switched_on=False)


def test_a_letter_edition_never_invites() -> None:
    assert not allowed(kind=WrapKind.MENTOR_LETTER)


@pytest.mark.parametrize("status", [WrapStatus.DRAFT, WrapStatus.ARCHIVED])
def test_only_live_or_preview_invites(status: WrapStatus) -> None:
    assert not allowed(status=status, allow_preview=True, production=False)


def test_a_preview_invites_only_when_asked_and_never_in_production() -> None:
    assert not allowed(status=WrapStatus.PREVIEW, production=False)
    assert not allowed(status=WrapStatus.PREVIEW, allow_preview=True, production=True)
    assert allowed(status=WrapStatus.PREVIEW, allow_preview=True, production=False)


@pytest.mark.parametrize("path", ["/wraps/platform_2026", "/home?wrap=platform_2026", "/"])
def test_a_path_in_the_app_is_kept(path: str) -> None:
    assert invite_path(path) == path


@pytest.mark.parametrize(
    "path", ["//evil.example/x", "https://evil.example", "wraps/x", "", "/a b", "/x\n"]
)
def test_a_link_off_the_app_is_refused(path: str) -> None:
    with pytest.raises(WrapRuleError):
        invite_path(path)
