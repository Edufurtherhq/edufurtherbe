"""What an Emailit webhook delivery means for a member's marketing email
(decisions 381 and 382): each unsubscribe and resubscribe is read with the
time Emailit gives it, so only the latest choice is applied."""

from __future__ import annotations

import datetime as dt
import hashlib
from typing import Any

import pytest

from app.domain.enums import MarketingChoice
from app.domain.marketing_consent import (
    Choice,
    MarketingEvents,
    address_hash,
    read_marketing_events,
)

OFF, ON = MarketingChoice.UNSUBSCRIBED, MarketingChoice.RESUBSCRIBED
AT = "2026-12-16T10:30:00.000Z"
WHEN = dt.datetime(2026, 12, 16, 10, 30, tzinfo=dt.UTC)


def event(kind: str, email: str | None, **object_: Any) -> dict[str, Any]:
    contact = None if email is None else {"id": "con_1", "email": email}
    return {"event_id": "evt_1", "type": kind, "data": {"object": {"contact": contact, **object_}}}


def test_an_unsubscribe_is_read_with_its_time_whatever_the_case() -> None:
    read = read_marketing_events(
        [
            event("email.unsubscribed", "Ada@Example.test", unsubscribed_at=AT),
            event("email.unsubscribed", "ada@example.test", unsubscribed_at=AT),
        ]
    )

    assert read == MarketingEvents(choices=(Choice("ada@example.test", OFF, WHEN),))


def test_a_resubscribe_is_read_with_its_own_time_field() -> None:
    """Its time is ``resubscribed_at``; an ``unsubscribed_at`` on it is not its time."""
    read = read_marketing_events(
        [
            event("email.resubscribed", "ada@example.test", resubscribed_at=AT),
            event("email.resubscribed", "obi@example.test", unsubscribed_at=AT),
        ]
    )

    assert read == MarketingEvents(
        choices=(
            Choice("ada@example.test", ON, WHEN),
            Choice("obi@example.test", ON, None),
        )
    )


def test_choices_keep_delivery_order() -> None:
    later = "2026-12-16T11:00:00+00:00"
    read = read_marketing_events(
        [
            event("email.resubscribed", "ada@example.test", resubscribed_at=later),
            event("email.unsubscribed", "ada@example.test", unsubscribed_at=AT),
        ]
    )

    assert [c.choice for c in read.choices] == [ON, OFF]
    assert read.choices[0].at == WHEN + dt.timedelta(minutes=30)


@pytest.mark.parametrize(
    "raw",
    [None, 7, "", "yesterday", "2026-12-16T10:30:00"],
    ids=["absent", "number", "empty", "words", "no-zone"],
)
def test_a_time_it_cannot_read_is_none(raw: object) -> None:
    """A time with no zone is not guessed at."""
    extra = {} if raw is None else {"unsubscribed_at": raw}
    read = read_marketing_events([event("email.unsubscribed", "ada@example.test", **extra)])

    assert read == MarketingEvents(choices=(Choice("ada@example.test", OFF, None),))


def test_a_time_with_an_offset_is_kept_as_that_instant() -> None:
    read = read_marketing_events(
        [
            event(
                "email.unsubscribed",
                "ada@example.test",
                unsubscribed_at="2026-12-16T11:30:00+01:00",
            )
        ]
    )

    assert read.choices[0].at == WHEN


def test_with_no_contact_the_recipient_address_is_used() -> None:
    read = read_marketing_events([event("email.unsubscribed", None, to="Obi@Example.test")])

    assert read == MarketingEvents(choices=(Choice("obi@example.test", OFF, None),))


def test_a_choice_with_no_address_is_counted_as_unreadable() -> None:
    read = read_marketing_events(
        [
            event("email.unsubscribed", None),
            {"type": "email.resubscribed"},
            event("email.unsubscribed", None, to=["two@example.test"]),
            {"type": "email.unsubscribed", "data": {"object": {"contact": {"email": "x"}}}},
            {"type": "email.resubscribed", "data": ["not an object"]},
        ]
    )

    assert read == MarketingEvents(unreadable=5)


def test_every_other_event_is_ignored() -> None:
    assert (
        read_marketing_events(
            [
                event("email.delivered", "ada@example.test"),
                event("subscriber.resubscribed", "ada@example.test"),
                {"type": 7},
                "not an event",
                7,
            ]
        )
        == MarketingEvents()
    )


def test_a_body_that_is_not_a_list_is_unreadable() -> None:
    assert read_marketing_events({"type": "email.unsubscribed"}) == MarketingEvents(unreadable=1)
    assert read_marketing_events(None) == MarketingEvents(unreadable=1)


def test_an_address_is_stored_only_as_the_hash_of_its_normal_form() -> None:
    expected = hashlib.sha256(b"ada@example.test").digest()

    assert address_hash(" Ada@Example.test ") == expected
    assert len(expected) == 32
