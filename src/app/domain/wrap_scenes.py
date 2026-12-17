"""Which scenes a mentor's letter plays, and which carousel pages it has
(decision 379, PRD 32 "The letter, scene by scene").

**The backend decides; the frontend renders the list and nothing else.** A
scene shows when its show rule holds, its edition switch
(``scenes.{key}.enabled``) is not off and the mentor's override does not hide
it: any "off" wins. The order is the frontend's (contract v2, 12 Dec); a
scene that does not show leaves no gap. The rules are the designer's handoff
(`wrap_badges`).

**Each tier has its own design** (owner, 15 Dec): an active mentor's months
are the ``consistency`` bars and they get the ``share``; a light mentor's are
the ``momentum`` line instead, and no share.

The carousel is the same story in nine pages at most, picked by the same
rules: a page whose scene does not show is left out.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

from app.domain.wrap_badges import WrapDoc
from app.domain.wrap_figures import LetterFigures
from app.domain.wraps import SCENES

__all__ = [
    "CAROUSEL_PAGES",
    "LETTER_SCENES",
    "RETIRED_SCENES",
    "carousel_pages",
    "scenes",
]

#: Every scene, in play order (the frontend's ``WRAP_SCENE_KEYS``, contract v2
#: of 12 Dec; 15 Dec: ``returning`` and ``stamps`` dropped, ``momentum`` back
#: as the light tier's months).
LETTER_SCENES = (
    "envelope",
    "member_since",
    "contents",
    "minutes",
    "reach",
    "consistency",
    "momentum",
    "rhythm",
    "share",
    "topics",
    "reviews",
    "archetype",
    "recap",
    "goals",
    "letter",
)
#: Keys a letter no longer plays, each to the scene that took its place:
#: ``reviews`` replaced ``rating``. A switch or a mentor's override naming the
#: old key still applies to the new one, so what the team turned off stays off.
RETIRED_SCENES = {"rating": "reviews"}
#: Every carousel page, in order (the frontend's ``WRAP_CAROUSEL_PAGES``).
CAROUSEL_PAGES = (
    "letter",
    "minutes",
    "reach",
    "consistency",
    "momentum",
    "rhythm",
    "share",
    "topics",
    "rating",
    "archetype",
    "ps",
)


def _shows(scene: str, figures: LetterFigures, doc: WrapDoc, flags: Mapping[str, Any]) -> bool:
    """The scene's own show rule, before any switch or override."""
    if scene == "consistency":
        return doc.tier == "active"
    if scene == "momentum":
        return doc.tier == "light"
    if scene == "rhythm":
        # Every mentor with a session (owner, 17 Dec).
        return any(figures.weekdays)
    if scene == "share":
        return figures.share_pct is not None and doc.tier == "active"
    if scene == "topics":
        return figures.top_topic is not None
    if scene == "reviews":
        return bool(figures.reviews)
    if scene == "archetype":
        return doc.archetype is not None
    if scene == "goals":
        return bool(flags.get("goals"))
    return True


def _names(scene: str) -> set[str]:
    """``scene`` and every retired key that now means it."""
    return {scene} | {old for old, new in RETIRED_SCENES.items() if new == scene}


def _switched_on(scene: str, flags: Mapping[str, Any]) -> bool:
    switches = flags.get(SCENES, {})
    return not any(
        isinstance(entry := switches.get(name), Mapping) and entry.get("enabled") is False
        for name in _names(scene)
    )


def scenes(
    figures: LetterFigures,
    doc: WrapDoc,
    flags: Mapping[str, Any],
    hidden: Collection[str] = (),
) -> list[str]:
    """The mentor's scenes, in play order. ``flags`` are the edition's
    effective switches (`domain.wraps.effective_flags`); ``hidden`` the
    mentor's override."""
    return [
        scene
        for scene in LETTER_SCENES
        if _shows(scene, figures, doc, flags)
        and _switched_on(scene, flags)
        and not _names(scene) & set(hidden)
    ]


def carousel_pages(shown: Collection[str], figures: LetterFigures) -> list[str]:
    """The carousel's pages for a letter showing ``shown``: the letter page
    and the P.S. always, the rating page with the reviews scene and a rating
    to show, every other
    page only with its scene, and page six is the share, else the topics,
    never both."""
    pages = [
        page
        for page in CAROUSEL_PAGES
        if page in ("letter", "ps")
        or page in shown
        or (page == "rating" and "reviews" in shown and figures.rating is not None)
    ]
    if "share" in pages and "topics" in pages:
        pages.remove("topics")
    return pages
