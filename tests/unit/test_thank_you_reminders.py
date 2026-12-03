"""The 24-hour rule and the reminders the automation sent (decision 372)."""

from __future__ import annotations

import datetime as dt

import pytest

from app.domain.enums import ThankYouInviteStatus
from app.domain.thank_you_reminders import (
    REMIND_INTERVAL,
    RemindSkip,
    last_reminded_at,
    remind_skip,
    remind_tag,
)
from app.domain.thank_you_videos import end_of_day, send_by

ASKED = dt.datetime(2026, 12, 10, 9, 0, tzinfo=dt.UTC)
DAY = dt.timedelta(days=1)


def test_no_reminder_before_the_first_automatic_one() -> None:
    assert last_reminded_at(reminded_at=None, asked_at=ASKED, consent_at=None, now=ASKED) is None


def test_the_automatic_reminders_count_once_their_time_has_passed() -> None:
    first, second = ASKED + 3 * DAY, ASKED + 6 * DAY

    assert last_reminded_at(reminded_at=None, asked_at=ASKED, consent_at=None, now=first) == first
    assert (
        last_reminded_at(reminded_at=None, asked_at=ASKED, consent_at=None, now=second - DAY)
        == first
    )
    assert (
        last_reminded_at(reminded_at=None, asked_at=ASKED, consent_at=None, now=second + DAY)
        == second
    )


def test_an_automatic_reminder_after_the_upload_began_was_never_sent() -> None:
    consent = ASKED + 4 * DAY

    found = last_reminded_at(
        reminded_at=None, asked_at=ASKED, consent_at=consent, now=ASKED + 30 * DAY
    )

    assert found == ASKED + 3 * DAY


def test_an_admin_reminder_counts_when_it_is_the_latest() -> None:
    admin = ASKED + 7 * DAY

    found = last_reminded_at(reminded_at=admin, asked_at=ASKED, consent_at=None, now=admin)

    assert found == admin
    earlier = ASKED + DAY
    assert (
        last_reminded_at(reminded_at=earlier, asked_at=ASKED, consent_at=None, now=ASKED + 4 * DAY)
        == ASKED + 3 * DAY
    )


NOW = ASKED + 10 * DAY
LATER = NOW + 30 * DAY


def test_an_invited_open_invite_never_reminded_may_be_reminded() -> None:
    assert (
        remind_skip(status=ThankYouInviteStatus.INVITED, expires_at=LATER, last=None, now=NOW)
        is None
    )


@pytest.mark.parametrize(
    "status", [s for s in ThankYouInviteStatus if s != ThankYouInviteStatus.INVITED]
)
def test_only_an_invited_invite_may_be_reminded(status: ThankYouInviteStatus) -> None:
    assert (
        remind_skip(status=status, expires_at=LATER, last=None, now=NOW) is RemindSkip.NOT_INVITED
    )


def test_an_expired_invite_is_not_reminded() -> None:
    found = remind_skip(status=ThankYouInviteStatus.INVITED, expires_at=NOW, last=None, now=NOW)

    assert found is RemindSkip.EXPIRED


def test_one_reminder_a_day_at_most() -> None:
    def skip(last: dt.datetime) -> RemindSkip | None:
        return remind_skip(
            status=ThankYouInviteStatus.INVITED, expires_at=LATER, last=last, now=NOW
        )

    assert skip(NOW - REMIND_INTERVAL + dt.timedelta(seconds=1)) is RemindSkip.REMINDED_RECENTLY
    assert skip(NOW) is RemindSkip.REMINDED_RECENTLY
    assert skip(NOW - REMIND_INTERVAL) is None
    assert dt.timedelta(hours=24) == REMIND_INTERVAL


def test_the_reminder_tag_names_its_campaign() -> None:
    assert remind_tag("thank-you-2026") == "ty-remind-thank-you-2026"


def test_send_by_is_the_day_the_invite_expires_at_the_end_of() -> None:
    day = dt.date(2027, 1, 31)

    assert send_by(end_of_day(day)) == day
    assert send_by(end_of_day(day) + dt.timedelta(microseconds=1)) == day + DAY
