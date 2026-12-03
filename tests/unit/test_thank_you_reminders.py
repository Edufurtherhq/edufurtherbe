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


INVITED = ThankYouInviteStatus.INVITED


def last(
    *,
    status: ThankYouInviteStatus = INVITED,
    reminded_at: dt.datetime | None = None,
    consent_at: dt.datetime | None = None,
    now: dt.datetime,
) -> dt.datetime | None:
    return last_reminded_at(
        status=status, reminded_at=reminded_at, asked_at=ASKED, consent_at=consent_at, now=now
    )


def test_no_reminder_before_the_first_automatic_one() -> None:
    assert last(now=ASKED) is None


def test_the_automatic_reminders_count_once_their_time_has_passed() -> None:
    first, second = ASKED + 3 * DAY, ASKED + 6 * DAY

    assert last(now=first) == first
    assert last(now=second - DAY) == first
    assert last(now=second + DAY) == second


def test_an_invited_invite_counts_the_automatic_reminders_after_consent() -> None:
    """The automation exits on the `video-received` tag, added when the clip is
    ready (status `uploaded`), not when the mentee ticks consent."""
    assert last(consent_at=ASKED + DAY, now=ASKED + 30 * DAY) == ASKED + 6 * DAY


def test_past_invited_only_the_reminders_before_consent_are_known_sent() -> None:
    found = last(
        status=ThankYouInviteStatus.UPLOADED, consent_at=ASKED + 4 * DAY, now=ASKED + 30 * DAY
    )

    assert found == ASKED + 3 * DAY


def test_an_admin_reminder_counts_when_it_is_the_latest() -> None:
    admin = ASKED + 7 * DAY

    assert last(reminded_at=admin, now=admin) == admin
    assert last(reminded_at=ASKED + DAY, now=ASKED + 4 * DAY) == ASKED + 3 * DAY


NOW = ASKED + 10 * DAY
LATER = NOW + 30 * DAY


def skip(
    *,
    status: ThankYouInviteStatus = INVITED,
    expires_at: dt.datetime = LATER,
    reminded_at: dt.datetime | None = None,
    asked_at: dt.datetime = ASKED,
    now: dt.datetime = NOW,
) -> RemindSkip | None:
    return remind_skip(
        status=status, expires_at=expires_at, reminded_at=reminded_at, asked_at=asked_at, now=now
    )


def test_an_invited_open_invite_never_reminded_may_be_reminded() -> None:
    assert skip() is None


@pytest.mark.parametrize("status", [s for s in ThankYouInviteStatus if s != INVITED])
def test_only_an_invited_invite_may_be_reminded(status: ThankYouInviteStatus) -> None:
    assert skip(status=status) is RemindSkip.NOT_INVITED


def test_an_expired_invite_is_not_reminded() -> None:
    assert skip(expires_at=NOW) is RemindSkip.EXPIRED


def test_one_reminder_a_day_at_most() -> None:
    assert skip(reminded_at=NOW - REMIND_INTERVAL + dt.timedelta(seconds=1)) is (
        RemindSkip.REMINDED_RECENTLY
    )
    assert skip(reminded_at=NOW) is RemindSkip.REMINDED_RECENTLY
    assert skip(reminded_at=NOW - REMIND_INTERVAL) is None
    assert dt.timedelta(hours=24) == REMIND_INTERVAL


@pytest.mark.parametrize("offset", [3 * DAY, 6 * DAY])
def test_an_automatic_reminder_due_within_a_day_either_side_refuses(
    offset: dt.timedelta,
) -> None:
    """An admin reminder at day 2 and 20 hours, then the automation's day-3
    reminder 4 hours later, would ask twice in a day."""
    due = ASKED + offset
    second = dt.timedelta(seconds=1)

    assert skip(now=due - REMIND_INTERVAL + second) is RemindSkip.REMINDED_RECENTLY
    assert skip(now=due - 4 * dt.timedelta(hours=1)) is RemindSkip.REMINDED_RECENTLY
    assert skip(now=due) is RemindSkip.REMINDED_RECENTLY
    assert skip(now=due + REMIND_INTERVAL - second) is RemindSkip.REMINDED_RECENTLY
    assert skip(now=due - REMIND_INTERVAL) is None
    assert skip(now=due + REMIND_INTERVAL) is None


def test_the_reminder_tag_names_its_campaign() -> None:
    assert remind_tag("thank-you-2026") == "ty-remind-thank-you-2026"


def test_send_by_is_the_day_the_invite_expires_at_the_end_of() -> None:
    day = dt.date(2027, 1, 31)

    assert send_by(end_of_day(day)) == day
    assert send_by(end_of_day(day) + dt.timedelta(microseconds=1)) == day + DAY
