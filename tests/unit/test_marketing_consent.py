"""What an Emailit webhook delivery means for a member's marketing email
(decision 381): an unsubscribe turns it off; nothing here turns it on."""

from __future__ import annotations

from typing import Any

from app.domain.marketing_consent import MarketingEvents, read_marketing_events


def event(kind: str, email: str | None, **object_: Any) -> dict[str, Any]:
    contact = None if email is None else {"id": "con_1", "email": email}
    return {"event_id": "evt_1", "type": kind, "data": {"object": {"contact": contact, **object_}}}


def test_an_unsubscribe_turns_marketing_off_whatever_the_case() -> None:
    read = read_marketing_events(
        [
            event("email.unsubscribed", "Ada@Example.test"),
            event("email.unsubscribed", "ada@example.test"),
        ]
    )

    assert read == MarketingEvents(unsubscribed=("ada@example.test",))


def test_a_resubscribe_is_counted_never_applied() -> None:
    """Emailit fires it when anyone resubscribes a contact, our own audience
    adds included, and a retried older batch could reorder it."""
    read = read_marketing_events(
        [
            event("email.unsubscribed", "ada@example.test"),
            event("email.resubscribed", "ada@example.test"),
        ]
    )

    assert read == MarketingEvents(unsubscribed=("ada@example.test",), resubscribed=1)


def test_with_no_contact_the_recipient_address_is_used() -> None:
    read = read_marketing_events([event("email.unsubscribed", None, to="Obi@Example.test")])

    assert read == MarketingEvents(unsubscribed=("obi@example.test",))


def test_an_unsubscribe_with_no_address_is_counted_as_unreadable() -> None:
    read = read_marketing_events(
        [
            event("email.unsubscribed", None),
            {"type": "email.unsubscribed"},
            event("email.unsubscribed", None, to=["two@example.test"]),
            {"type": "email.unsubscribed", "data": {"object": {"contact": {"email": "x"}}}},
        ]
    )

    assert read == MarketingEvents(unreadable=4)


def test_every_other_event_is_ignored() -> None:
    assert (
        read_marketing_events([event("email.delivered", "ada@example.test"), "not an event", 7])
        == MarketingEvents()
    )


def test_a_body_that_is_not_a_list_is_unreadable() -> None:
    assert read_marketing_events({"type": "email.unsubscribed"}) == MarketingEvents(unreadable=1)
    assert read_marketing_events(None) == MarketingEvents(unreadable=1)
