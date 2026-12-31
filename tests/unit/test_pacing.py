"""The one rule for whether a job has time to start another row."""

from __future__ import annotations

import datetime as dt
import logging

import httpx
import pytest
from tests.deadlines import with_left

from app.infra.clients import emailit, meetings, notifications, posthog, web_push
from app.infra.pacing import NO_DEADLINE, ROW_ALLOWANCE_SECONDS, Deadline


def test_a_row_starts_only_with_its_whole_allowance_left() -> None:
    assert not with_left(ROW_ALLOWANCE_SECONDS).stops("a step")
    assert with_left(ROW_ALLOWANCE_SECONDS - 0.001).stops("a step")


def test_the_stop_is_logged_by_step(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)

    with_left(0.0).stops("calendar checks")

    assert [record.getMessage() for record in caplog.records] == [
        "calendar checks stopped at the job's time budget"
    ]


def test_a_spent_budget_allows_nothing_even_a_step_that_needs_no_allowance() -> None:
    assert with_left(0.001).allows()
    assert not with_left(0.0).allows()
    assert not with_left(-1.0).allows()


def test_after_is_the_budget_from_now() -> None:
    now = [100.0]
    deadline = Deadline.after(dt.timedelta(seconds=45), clock=lambda: now[0])

    now[0] = 144.0
    assert deadline.allows()
    now[0] = 145.0
    assert not deadline.allows()


def test_no_deadline_never_stops_a_request() -> None:
    assert NO_DEADLINE.allows()
    assert not NO_DEADLINE.stops("a request's own send")


@pytest.mark.parametrize(
    "timeout",
    [emailit.TIMEOUT, meetings.TIMEOUT, notifications.TIMEOUT, posthog.TIMEOUT, web_push.TIMEOUT],
)
def test_the_allowance_covers_two_reads_of_every_paced_vendor(timeout: httpx.Timeout) -> None:
    """A call and its one retry. Raise a client's timeout and this says the
    allowance no longer covers it."""
    assert 2 * float(timeout.read or 0.0) <= ROW_ALLOWANCE_SECONDS
