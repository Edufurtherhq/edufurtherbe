"""The Mentor Wrap's canonical topics and their two families (decision 379,
the designer's handoff of 11 Dec, "Topic mapping").

A held session's topics are service offering slugs (`wrap_figures.Held`).
The wrap counts them by **canonical topic**: the six offerings, with school
and program selection as one, because the designer's table counts them as
one. Each canonical topic belongs to one family, which a mentor with few
sessions is named for (`wrap_badges`). A session with no offering, a
"General Guidance" one, has no canonical topic and is left out of every
topic count.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

__all__ = [
    "CANONICAL_TOPICS",
    "PATHFINDER",
    "WORDSMITH",
    "CanonicalTopic",
    "canonical_of",
    "families_of",
]

WORDSMITH = "wordsmith"
PATHFINDER = "pathfinder"


@dataclass(frozen=True, slots=True)
class CanonicalTopic:
    key: str
    display_name: str
    family: str
    #: The offering slugs it gathers.
    offerings: tuple[str, ...]


#: In the order the goal quiz offers them; a tie between two topics follows it.
CANONICAL_TOPICS: tuple[CanonicalTopic, ...] = (
    CanonicalTopic(
        "document-preparation", "Document preparation", WORDSMITH, ("document-preparation",)
    ),
    CanonicalTopic(
        "interview-preparation", "Interview preparation", WORDSMITH, ("interview-preparation",)
    ),
    CanonicalTopic("test-preparation", "Test preparation", WORDSMITH, ("test-preparation",)),
    CanonicalTopic(
        "school-program-selection",
        "School and program selection",
        PATHFINDER,
        ("school-selection", "program-selection"),
    ),
    CanonicalTopic(
        "scholarships-financial-aid",
        "Scholarships and financial aid",
        PATHFINDER,
        ("scholarships-financial-aid",),
    ),
)
_BY_OFFERING = {slug: topic for topic in CANONICAL_TOPICS for slug in topic.offerings}


def canonical_of(offerings: Iterable[str]) -> frozenset[str]:
    """The canonical topics a session's offering slugs make; an unknown slug
    adds none."""
    return frozenset(_BY_OFFERING[slug].key for slug in offerings if slug in _BY_OFFERING)


def families_of(offerings: Iterable[str]) -> frozenset[str]:
    """The families a session's offering slugs belong to."""
    return frozenset(_BY_OFFERING[slug].family for slug in offerings if slug in _BY_OFFERING)
