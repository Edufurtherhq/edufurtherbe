"""Which scenes a mentor's letter plays, and which carousel pages it has
(decision 379, PRD 32 "The letter, scene by scene").

**The backend decides; the frontend renders the list and nothing else.** A
scene shows when its show rule holds, its edition switch
(``scenes.{key}.enabled``) is not off and the mentor's override does not hide
it: any "off" wins. The order is the design's (LetterV2's ``SEQ``); a scene
that does not show leaves no gap.

The carousel is the same story in nine pages at most, picked by the same
rules: a page whose scene does not show is left out.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

from app.domain.wrap_figures import LetterFigures
from app.domain.wraps import SCENES

__all__ = ["CAROUSEL_PAGES", "LETTER_SCENES", "MOMENTUM_BELOW", "carousel_pages", "scenes"]

#: Every scene, in play order (the frontend's ``WRAP_SCENE_KEYS``).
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
    "rating",
    "archetype",
    "recap",
    "goals",
    "letter",
)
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
#: Fewer active months than this tells the momentum story instead of the
#: consistency one; exactly one of the two shows.
MOMENTUM_BELOW = 6


def _shows(scene: str, figures: LetterFigures, flags: Mapping[str, Any]) -> bool:
    """The scene's own show rule, before any switch or override."""
    if scene == "consistency":
        return figures.active_months >= MOMENTUM_BELOW
    if scene == "momentum":
        return figures.active_months < MOMENTUM_BELOW
    if scene == "share":
        return figures.share_pct is not None
    if scene == "topics":
        # Two or more topics make the quiz; one shows its bar alone.
        return bool(figures.topics)
    if scene == "rating":
        return figures.rating is not None
    if scene == "goals":
        return bool(flags.get("goals"))
    return True


def _switched_on(scene: str, flags: Mapping[str, Any]) -> bool:
    entry = flags.get(SCENES, {}).get(scene)
    return not (isinstance(entry, Mapping) and entry.get("enabled") is False)


def scenes(
    figures: LetterFigures, flags: Mapping[str, Any], hidden: Collection[str] = ()
) -> list[str]:
    """The mentor's scenes, in play order. ``flags`` are the edition's
    effective switches (`domain.wraps.effective_flags`); ``hidden`` the
    mentor's override."""
    return [
        scene
        for scene in LETTER_SCENES
        if _shows(scene, figures, flags) and _switched_on(scene, flags) and scene not in hidden
    ]


def carousel_pages(shown: Collection[str]) -> list[str]:
    """The carousel's pages for a letter showing ``shown``: the letter page
    and the P.S. always, every other page only with its scene, and page six
    is the share, else the topics, never both."""
    pages = [page for page in CAROUSEL_PAGES if page in ("letter", "ps") or page in shown]
    if "share" in pages and "topics" in pages:
        pages.remove("topics")
    return pages
