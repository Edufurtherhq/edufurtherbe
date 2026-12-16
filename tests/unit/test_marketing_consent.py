"""What an Emailit unsubscribe means for a member's marketing email
(PR 3, decision 381): the last word per person in a delivery wins."""

from __future__ import annotations

from typing import Any

from app.domain.marketing_consent import MarketingChoice, marketing_choices


def event(kind: str, email: str | None, contact_id: str = "con_1") -> dict[str, Any]:
    contact = None if email is None else {"id": contact_id, "email": email}
    return {"event_id": "evt_1", "type": kind, "data": {"object": {"contact": contact}}}


def test_an_unsubscribe_turns_marketing_off() -> None:
    assert marketing_choices([event("email.unsubscribed", "ada@example.test")]) == [
        MarketingChoice("ada@example.test", subscribed=False)
    ]


def test_a_resubscribe_turns_it_back_on() -> None:
    assert marketing_choices([event("email.resubscribed", "ada@example.test")]) == [
        MarketingChoice("ada@example.test", subscribed=True)
    ]


def test_the_last_event_for_a_person_wins_whatever_the_case() -> None:
    """Emailit sends a batch oldest first."""
    found = marketing_choices(
        [
            event("email.unsubscribed", "Ada@Example.test"),
            event("email.unsubscribed", "obi@example.test"),
            event("email.resubscribed", "ada@example.test"),
        ]
    )

    assert sorted(found, key=lambda c: c.email) == [
        MarketingChoice("ada@example.test", subscribed=True),
        MarketingChoice("obi@example.test", subscribed=False),
    ]


def test_every_other_event_and_anything_malformed_is_ignored() -> None:
    assert (
        marketing_choices(
            [
                event("email.delivered", "ada@example.test"),
                event("email.unsubscribed", None),
                {"type": "email.unsubscribed"},
                {"type": "email.unsubscribed", "data": {"object": {"contact": {"email": 7}}}},
                {"type": "email.unsubscribed", "data": {"object": {"contact": {"email": "x"}}}},
                "not an event",
            ]
        )
        == []
    )


def test_a_body_that_is_not_a_list_holds_no_choice() -> None:
    assert marketing_choices({"type": "email.unsubscribed"}) == []
