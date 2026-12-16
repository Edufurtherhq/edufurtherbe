"""Every member mirrored as an Emailit contact (decision 377): the rules.

**Two audiences say where onboarding stands**: one for members who finished it,
one for those who have not, and a member is in exactly one. Emailit's segments
filter on audience membership and its automations start on "added to
audience", so no `onboarding_completed` field is kept beside them.

**The role is a field and a tag.** ``role`` is ``mentee``, ``mentor`` or
``both``, and each role a member holds is a ``role-mentee`` or ``role-mentor``
tag, so a campaign can pick either way. Roles are profile existence, as
everywhere else (`PrimaryRole`, package D2): an approved mentor profile makes a
mentor, a mentee goal makes a mentee. A member with neither yet (a new sign-up)
takes the dashboard they chose. Admin grants are never synced.

**Lifecycle tags mark milestones** (decision 380): one tag per `Milestone` a
member has reached, worked out from the database at sync time like the role,
so the contact exists before its tags and a missed moment is repaired by the
reconcile. Only members who joined on or after the launch (``lifecycle``) carry
them, and they are never removed: Emailit's series start on them.

**Nothing here decides who may be mirrored.** The facts arrive with
``sendable`` already read by `analytics_scope.sendable` (not deleted, not
internal), the rule for anything about a person that leaves for a vendor.
"""

from __future__ import annotations

import datetime as dt
import enum
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from app.domain.enums import PrimaryRole

__all__ = [
    "MEMBER_FIELDS",
    "MENTEE_TAG",
    "MENTOR_TAG",
    "ROLE_FIELD",
    "MemberAudiences",
    "MemberContact",
    "MemberFacts",
    "MemberRole",
    "Milestone",
    "ObservedContact",
    "ObservedSubscriber",
    "census",
    "drifted",
    "member_contact",
    "member_role",
]

#: Profile fields a contact carries, directly or through the role: a save that
#: sends one of them queues a sync.
MEMBER_FIELDS = frozenset({"first_name", "last_name", "primary_role"})

#: The custom field carrying the member's role.
ROLE_FIELD = "role"
MENTEE_TAG = "role-mentee"
MENTOR_TAG = "role-mentor"


class Milestone(enum.StrEnum):
    """A lifecycle milestone, and the Emailit tag that marks it."""

    ONBOARDING_STARTED = "onboarding-started"
    MENTOR_APPLIED = "mentor-applied"
    MENTOR_APPROVED = "mentor-approved"
    FIRST_SESSION_BOOKED = "first-session-booked"
    SESSION_ATTENDED = "session-attended"
    SESSION_MISSED = "session-missed"


class MemberRole(enum.StrEnum):
    MENTEE = "mentee"
    MENTOR = "mentor"
    BOTH = "both"


#: The tags each role carries.
_ROLE_TAGS: Mapping[MemberRole, frozenset[str]] = {
    MemberRole.MENTEE: frozenset({MENTEE_TAG}),
    MemberRole.MENTOR: frozenset({MENTOR_TAG}),
    MemberRole.BOTH: frozenset({MENTEE_TAG, MENTOR_TAG}),
}


@dataclass(frozen=True, slots=True)
class MemberAudiences:
    """This environment's two audience ids, and when its lifecycle tags start
    (``None``, never). Staging and production share one Emailit workspace, so
    each environment sets its own."""

    complete: str
    incomplete: str
    lifecycle_from: dt.datetime | None = None


@dataclass(frozen=True, slots=True)
class MemberFacts:
    """What the database says about one member, read at send time. Names
    arrive escaped for Emailit, which renders values raw."""

    email: str
    first_name: str | None
    last_name: str | None
    sendable: bool
    onboarded: bool
    approved_mentor: bool
    has_mentee_goal: bool
    primary_role: PrimaryRole
    #: Joined on or after the lifecycle launch, so owed its milestone tags.
    lifecycle: bool = False
    milestones: frozenset[Milestone] = frozenset()


@dataclass(frozen=True, slots=True)
class MemberContact:
    """The contact a sendable member should have, and the audience they
    should not be subscribed to."""

    email: str
    first_name: str | None
    last_name: str | None
    role: MemberRole
    tags: frozenset[str]
    untags: frozenset[str]
    audience: str
    leaves: str
    #: The lifecycle tags among ``tags``: what the reconcile checks are there.
    owed: frozenset[str] = frozenset()

    @property
    def custom_fields(self) -> dict[str, str]:
        return {ROLE_FIELD: self.role.value}


@dataclass(frozen=True, slots=True)
class ObservedSubscriber:
    """One audience membership as Emailit lists it."""

    audience: str
    subscribed: bool
    first_name: str | None
    last_name: str | None
    role: str | None
    tags: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class ObservedContact:
    """What Emailit holds on a contact itself, whatever its audiences."""

    role: str | None
    tags: frozenset[str] = frozenset()


def member_role(facts: MemberFacts) -> MemberRole:
    """Mentor by an approved profile, mentee by a goal; with neither, the
    dashboard the member chose."""
    if facts.approved_mentor and facts.has_mentee_goal:
        return MemberRole.BOTH
    if facts.approved_mentor:
        return MemberRole.MENTOR
    if facts.has_mentee_goal:
        return MemberRole.MENTEE
    return MemberRole(facts.primary_role.value)


def member_contact(facts: MemberFacts, audiences: MemberAudiences) -> MemberContact | None:
    """The contact ``facts`` call for, or ``None`` when the member may not be
    mirrored: they are then taken out of both audiences and never upserted."""
    if not facts.sendable:
        return None
    role = member_role(facts)
    tags = _ROLE_TAGS[role]
    owed = frozenset(m.value for m in facts.milestones) if facts.lifecycle else frozenset()
    audience, leaves = (
        (audiences.complete, audiences.incomplete)
        if facts.onboarded
        else (audiences.incomplete, audiences.complete)
    )
    return MemberContact(
        email=facts.email,
        first_name=facts.first_name,
        last_name=facts.last_name,
        role=role,
        tags=tags | owed,
        untags=frozenset({MENTEE_TAG, MENTOR_TAG}) - tags,
        audience=audience,
        leaves=leaves,
        owed=owed,
    )


def drifted(contact: MemberContact | None, observed: Mapping[str, ObservedSubscriber]) -> bool:
    """Emailit disagrees with what the member should have, in a way a sync
    would change. ``observed`` is the member's memberships by audience id.

    **An opt-out is never drift**: unsubscribed in the right audience is where
    the member chose to be; an unsubscribed record in the other audience is
    kept, and the sync never adds an opted-out member to the right one
    (`push_member`). Without a contact, a subscribed membership anywhere is
    drift (a deleted or internal account still mirrored). A name we do not
    hold is never sent, so it is not compared; of the tags, only the owed
    lifecycle ones are (a missing one would never start its series).
    """
    subscribed = {key for key, found in observed.items() if found.subscribed}
    if contact is None:
        return bool(subscribed)
    if contact.leaves in subscribed:
        return True
    here = observed.get(contact.audience)
    if here is None:
        return not any(not found.subscribed for found in observed.values())
    if not here.subscribed:
        return False
    return (
        bool(contact.owed - here.tags)
        or here.role != contact.role.value
        or any(
            ours is not None and ours != theirs
            for ours, theirs in (
                (contact.first_name, here.first_name),
                (contact.last_name, here.last_name),
            )
        )
    )


def census(facts: Iterable[MemberFacts], audiences: MemberAudiences) -> dict[str, int]:
    """How many members are mirrored, into which audience and with which role:
    counts only, for a dry run that must print no name or address."""
    counts = {"members": 0, "not_mirrored": 0, "complete": 0, "incomplete": 0}
    counts |= {role.value: 0 for role in MemberRole}
    for member in facts:
        counts["members"] += 1
        contact = member_contact(member, audiences)
        if contact is None:
            counts["not_mirrored"] += 1
            continue
        counts["complete" if contact.audience == audiences.complete else "incomplete"] += 1
        counts[contact.role.value] += 1
    return counts
