"""Which audience, role and tags a member's Emailit contact has (decision 377),
and when Emailit has drifted from it."""

from __future__ import annotations

import dataclasses

import pytest

from app.domain.enums import PrimaryRole
from app.domain.member_sync import (
    MENTEE_TAG,
    MENTOR_TAG,
    MemberAudiences,
    MemberFacts,
    MemberRole,
    Milestone,
    ObservedSubscriber,
    census,
    drifted,
    member_contact,
    member_role,
)

TARGETS = MemberAudiences(complete="aud_done", incomplete="aud_todo")

MEMBER = MemberFacts(
    email="ada@example.test",
    first_name="Ada",
    last_name="Obi",
    sendable=True,
    onboarded=True,
    approved_mentor=False,
    has_mentee_goal=True,
    primary_role=PrimaryRole.MENTEE,
)


def facts(**changes: object) -> MemberFacts:
    return dataclasses.replace(MEMBER, **changes)  # type: ignore[arg-type]


def seen(
    audience: str,
    *,
    subscribed: bool = True,
    first: str | None = "Ada",
    last: str | None = "Obi",
    role: str | None = "mentee",
) -> dict[str, ObservedSubscriber]:
    return {audience: ObservedSubscriber(audience, subscribed, first, last, role)}


@pytest.mark.parametrize(
    ("approved", "goal", "chosen", "expected"),
    [
        (True, True, PrimaryRole.MENTEE, MemberRole.BOTH),
        (True, False, PrimaryRole.MENTEE, MemberRole.MENTOR),
        (False, True, PrimaryRole.MENTOR, MemberRole.MENTEE),
        (False, False, PrimaryRole.MENTOR, MemberRole.MENTOR),
        (False, False, PrimaryRole.MENTEE, MemberRole.MENTEE),
    ],
)
def test_the_role_is_profile_existence_then_the_chosen_dashboard(
    approved: bool, goal: bool, chosen: PrimaryRole, expected: MemberRole
) -> None:
    member = facts(approved_mentor=approved, has_mentee_goal=goal, primary_role=chosen)
    assert member_role(member) is expected


def test_an_onboarded_member_joins_complete_and_leaves_incomplete() -> None:
    contact = member_contact(MEMBER, TARGETS)

    assert contact is not None
    assert (contact.audience, contact.leaves) == ("aud_done", "aud_todo")
    assert contact.custom_fields == {"role": "mentee"}
    assert contact.tags == {MENTEE_TAG}
    assert contact.untags == {MENTOR_TAG}


def test_a_member_still_onboarding_joins_incomplete() -> None:
    contact = member_contact(facts(onboarded=False), TARGETS)

    assert contact is not None
    assert (contact.audience, contact.leaves) == ("aud_todo", "aud_done")


def test_both_roles_carry_both_tags_and_remove_none() -> None:
    contact = member_contact(facts(approved_mentor=True), TARGETS)

    assert contact is not None
    assert contact.role is MemberRole.BOTH
    assert contact.tags == {MENTEE_TAG, MENTOR_TAG}
    assert contact.untags == frozenset()


def test_a_member_who_may_not_be_mirrored_has_no_contact() -> None:
    assert member_contact(facts(sendable=False), TARGETS) is None


def test_a_member_in_step_has_not_drifted() -> None:
    contact = member_contact(MEMBER, TARGETS)

    assert not drifted(contact, seen("aud_done"))
    # An unsubscribed record left in the other audience is the opt-out, kept.
    assert not drifted(contact, seen("aud_done") | seen("aud_todo", subscribed=False))


@pytest.mark.parametrize(
    "observed",
    [
        {},
        seen("aud_todo"),
        seen("aud_done") | seen("aud_todo"),
        seen("aud_done", first="Adaeze"),
        seen("aud_done", last=None),
        seen("aud_done", role="mentor"),
    ],
    ids=["missing", "wrong-audience", "still-in-other", "first-name", "last-name", "role"],
)
def test_a_member_out_of_step_has_drifted(observed: dict[str, ObservedSubscriber]) -> None:
    assert drifted(member_contact(MEMBER, TARGETS), observed)


def test_an_opt_out_in_the_right_audience_is_never_drift() -> None:
    """Otherwise every night would queue a sync for somebody who left, and
    nothing could ever bring them back in step."""
    contact = member_contact(MEMBER, TARGETS)

    assert not drifted(contact, seen("aud_done", subscribed=False, first="Old", role=None))


def test_a_member_who_opted_out_before_moving_has_not_drifted() -> None:
    """The unsubscribe link turned off the audience they were on; the sync
    will not subscribe them to the other, so the nightly run must not keep
    asking it to."""
    contact = member_contact(MEMBER, TARGETS)

    assert not drifted(contact, seen("aud_todo", subscribed=False))


def test_a_name_we_do_not_hold_is_not_compared() -> None:
    contact = member_contact(facts(first_name=None), TARGETS)

    assert not drifted(contact, seen("aud_done", first="Ada"))


def test_a_member_who_may_not_be_mirrored_drifts_only_while_subscribed() -> None:
    assert drifted(None, seen("aud_todo"))
    assert not drifted(None, seen("aud_todo", subscribed=False))
    assert not drifted(None, {})


def test_the_census_counts_without_naming_anybody() -> None:
    members = [
        MEMBER,
        facts(onboarded=False, has_mentee_goal=False, primary_role=PrimaryRole.MENTOR),
        facts(approved_mentor=True),
        facts(sendable=False),
    ]

    assert census(members, TARGETS) == {
        "members": 4,
        "not_mirrored": 1,
        "complete": 2,
        "incomplete": 1,
        "mentee": 1,
        "mentor": 1,
        "both": 1,
    }


# --------------------------------------------------------------------------
# Lifecycle tags (decision 380)
# --------------------------------------------------------------------------

EVERY = frozenset(Milestone)


def test_every_milestone_has_its_own_tag() -> None:
    assert {m.value for m in Milestone} == {
        "onboarding-started",
        "mentor-applied",
        "mentor-approved",
        "first-session-booked",
        "session-attended",
        "session-missed",
    }


def test_a_lifecycle_member_carries_a_tag_per_milestone_reached() -> None:
    reached = frozenset({Milestone.ONBOARDING_STARTED, Milestone.SESSION_MISSED})

    contact = member_contact(facts(lifecycle=True, milestones=reached), TARGETS)

    assert contact is not None
    assert contact.tags == {MENTEE_TAG, "onboarding-started", "session-missed"}
    assert contact.owed == {"onboarding-started", "session-missed"}


def test_a_member_from_before_launch_gets_no_lifecycle_tag() -> None:
    contact = member_contact(facts(lifecycle=False, milestones=EVERY), TARGETS)

    assert contact is not None
    assert contact.tags == {MENTEE_TAG}
    assert contact.owed == frozenset()


def test_a_lifecycle_tag_is_never_removed() -> None:
    contact = member_contact(facts(lifecycle=True, milestones=frozenset()), TARGETS)

    assert contact is not None
    assert contact.untags == {MENTOR_TAG}


def test_a_lifecycle_member_missing_an_owed_tag_has_drifted() -> None:
    contact = member_contact(
        facts(lifecycle=True, milestones=frozenset({Milestone.MENTOR_APPLIED})), TARGETS
    )
    lacking = {"aud_done": ObservedSubscriber("aud_done", True, "Ada", "Obi", "mentee")}
    holding = {
        "aud_done": ObservedSubscriber(
            "aud_done", True, "Ada", "Obi", "mentee", tags=frozenset({"mentor-applied"})
        )
    }

    assert drifted(contact, lacking)
    assert not drifted(contact, holding)


def test_tags_beyond_the_owed_ones_are_not_drift() -> None:
    """Role tags and campaign tags are not compared: only what the series need."""
    contact = member_contact(facts(lifecycle=False), TARGETS)
    observed = {"aud_done": ObservedSubscriber("aud_done", True, "Ada", "Obi", "mentee")}

    assert not drifted(contact, observed)
