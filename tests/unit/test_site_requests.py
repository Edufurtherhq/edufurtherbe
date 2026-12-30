"""How a site form reads to the team, and what switching the forms on needs."""

from __future__ import annotations

from typing import Any

import pytest

from app.core.config import Settings
from app.core.errors import ConfigurationError
from app.domain.enums import SiteRequestKind
from app.domain.notifications import Notification
from app.domain.site_requests import INBOX_SETTINGS, request_details, request_title
from app.infra.clients.notifications import site_requests_gaps
from app.main import create_app

NO_TEMPLATE = "no email template configured for site_request_received"
READY: dict[str, Any] = {
    "partnerships_inbox": "partnerships@example.com",
    "nominations_inbox": "nominations@example.com",
    "support_inbox": "support@example.com",
    "email_templates": {str(Notification.SITE_REQUEST_RECEIVED): "emailit:tem_1"},
}


def test_the_forms_ship_off_and_off_needs_nothing() -> None:
    off = Settings(_env_file=None, partnerships_inbox=" ", nominations_inbox=" ", support_inbox="")

    assert off.site_requests_enabled is False
    assert (off.partnerships_inbox, off.nominations_inbox, off.support_inbox) == (None, None, None)
    assert site_requests_gaps(off) == []


def test_on_they_need_every_inbox_and_a_template() -> None:
    assert site_requests_gaps(Settings(_env_file=None, site_requests_enabled=True)) == [
        "PARTNERSHIPS_INBOX is not set",
        "NOMINATIONS_INBOX is not set",
        "SUPPORT_INBOX is not set",
        NO_TEMPLATE,
    ]
    assert site_requests_gaps(Settings(_env_file=None, site_requests_enabled=True, **READY)) == []


def test_every_form_has_an_inbox() -> None:
    assert set(INBOX_SETTINGS) == set(SiteRequestKind)


def test_a_sender_with_no_template_id_is_no_template() -> None:
    """``emailit:`` alone would pass a check for a value and fail every send."""
    named = {**READY, "email_templates": {str(Notification.SITE_REQUEST_RECEIVED): "emailit:"}}

    assert site_requests_gaps(Settings(_env_file=None, site_requests_enabled=True, **named)) == [
        NO_TEMPLATE
    ]


def test_the_app_refuses_to_start_with_nobody_to_read_them() -> None:
    with pytest.raises(ConfigurationError, match="SITE_REQUESTS_ENABLED is on but"):
        create_app(Settings(_env_file=None, site_requests_enabled=True))


def test_details_keep_the_form_s_order_and_leave_out_what_was_not_given() -> None:
    stored = {"nominee_agreed": False, "nominee_name": "Chi", "nominator_name": "Ben"}

    assert request_details(stored) == "Nominated by: Ben\nNominee: Chi\nThey have agreed: No"


def test_a_title_names_the_form_and_the_sender() -> None:
    assert request_title(SiteRequestKind.PAID_INTEREST, {"name": "Dayo"}) == (
        "[Site] paid interest: Dayo"
    )
