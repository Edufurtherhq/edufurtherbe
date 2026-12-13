"""The letter's closing sentences and its length (decision 379, owner 13 Dec).

The design's letters end with sentences only some mentors earn. **The words
are the PM's** (``closings`` in the content file, approved with the rest of
the letter); **which apply is the server's**, from the figures and the
computed doc, so nobody edits a result by hand. A sentence the file gives no
words for is never shown.

**The body fits the card.** The letter's paragraphs, personal line and
closings together stay within `BODY_MAX_WORDS` (the P.S. is not counted):
when they would not, closings drop in `Closing.drop` order, lowest first, and
on a tie the later one. The PM's own paragraphs are never cut; words that run
over by themselves are refused when the file is loaded and flagged by the
report (`over_limit`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from app.domain.analytics import whole
from app.domain.wrap_badges import WrapDoc
from app.domain.wrap_figures import LetterFigures

__all__ = [
    "BODY_MAX_WORDS",
    "CLOSING_KEYS",
    "CLOSING_PLACEHOLDERS",
    "QUOTE_MAX_CHARS",
    "Closing",
    "earned",
    "fitted",
    "words",
]

#: The letter body's limit, P.S. excluded: the card is fixed-height (frontend
#: PR #818, 19 lines in the 314px column).
BODY_MAX_WORDS = 160
#: A review quoted in a closing is at most this long.
QUOTE_MAX_CHARS = 160
#: The topic whose busy mentors helped mentees "put into words" who they are.
WORDS_TOPIC = "document-preparation"

#: Every closing the file may give words for, in reading order.
CLOSING_KEYS = (
    "founding",
    "put_into_words",
    "momentum",
    "five_star_quote",
    "five_star_all",
    "five_star_one",
    "mentee_quote",
    "share",
    "anchor",
    "recommend_named",
    "recommend",
)
#: The names only a closing may hold.
CLOSING_PLACEHOLDERS = frozenset({"review_text", "one_in", "archetype_name"})

#: Where each goes: 1 extends paragraph 2; the rest are new paragraphs after
#: the PM's, in this order (the design's P4, P5 and the last).
_PARAGRAPH = {
    "founding": 1,
    "put_into_words": 4,
    "momentum": 4,
    "five_star_quote": 4,
    "five_star_all": 4,
    "five_star_one": 4,
    "mentee_quote": 4,
    "share": 5,
    "anchor": 5,
    "recommend_named": 6,
    "recommend": 6,
}
#: Which goes first when the body runs over: lowest first (frontend, 13 Dec).
_DROP = {
    "founding": 3,
    "put_into_words": 1,
    "momentum": 3,
    "five_star_quote": 5,
    "five_star_all": 5,
    "five_star_one": 5,
    "mentee_quote": 2,
    "share": 4,
    "anchor": 2,
    "recommend_named": 6,
    "recommend": 6,
}
_NUMBER_WORDS = ("", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten")


@dataclass(frozen=True, slots=True)
class Closing:
    """One sentence this mentor earns, and what only it fills."""

    key: str
    values: dict[str, str] = field(default_factory=dict)

    @property
    def paragraph(self) -> int:
        return _PARAGRAPH[self.key]

    @property
    def drop(self) -> int:
        return _DROP[self.key]


def words(text: str) -> int:
    return len(text.split())


def _short(text: str) -> bool:
    return len(text) <= QUOTE_MAX_CHARS


def _review_lines(figures: LetterFigures) -> list[Closing]:
    """The five-star sentence from the all-ratings aggregate, never from the
    written reviews alone, and only when every rating is the top one (not a
    mean that rounds to 5.0); else the newest short written review."""
    rating, written = figures.rating, figures.reviews
    if rating is not None and rating.all_top:
        if rating.count == 1:
            only = written[0] if len(written) == 1 and written[0].stars == 5.0 else None
            if only is not None and _short(only.text):
                return [Closing("five_star_quote", {"review_text": only.text})]
            return [Closing("five_star_one")]
        return [Closing("five_star_all")]
    if written and _short(written[0].text):
        return [Closing("mentee_quote", {"review_text": written[0].text})]
    return []


def _one_in(share_pct: float | None) -> str | None:
    """The share page's "one in every N minutes", or ``None`` under 2."""
    if share_pct is None or share_pct <= 0:
        return None
    n = max(1, whole(100 / share_pct))
    if n < 2:
        return None
    return _NUMBER_WORDS[n] if n <= 10 else f"{n:,}"


def earned(figures: LetterFigures, doc: WrapDoc) -> list[Closing]:
    """Every closing this mentor's year earns, in reading order."""
    stamps = {badge.key for badge in doc.stamps}
    found: list[Closing] = []
    if "founding_mentor" in stamps:
        found.append(Closing("founding"))
    top = figures.top_topic
    if doc.tier == "active" and top is not None and top.key == WORDS_TOPIC:
        found.append(Closing("put_into_words"))
    if "momentum_maker" in stamps:
        found.append(Closing("momentum"))
    found += _review_lines(figures)
    one_in = _one_in(figures.share_pct)
    if one_in is not None:
        found.append(Closing("share", {"one_in": one_in}))
    archetype = doc.archetype
    if archetype is not None and archetype.key == "anchor":
        found.append(Closing("anchor"))
    if archetype is not None:
        # "The Wordsmith" reads "We call Goodness the Wordsmith".
        name = archetype.name[0].lower() + archetype.name[1:]
        found.append(Closing("recommend_named", {"archetype_name": name}))
    else:
        found.append(Closing("recommend"))
    return found


def fitted(
    paragraphs: Sequence[str], sentences: Sequence[tuple[Closing, str]], limit: int
) -> list[str]:
    """``paragraphs`` with the filled ``sentences`` placed, dropping closings
    (lowest `Closing.drop` first, the later on a tie) until the whole body is
    within ``limit`` words or none is left."""
    kept = list(sentences)
    total = sum(words(p) for p in paragraphs) + sum(words(text) for _, text in kept)
    while kept and total > limit:
        order = sorted(range(len(kept)), key=lambda i: (kept[i][0].drop, -i))
        _, text = kept.pop(order[0])
        total -= words(text)
    body = list(paragraphs)
    extra: dict[int, list[str]] = {}
    for closing, text in kept:
        if closing.paragraph == 1 and len(body) > 1:
            body[1] = f"{body[1]} {text}"
        else:
            extra.setdefault(closing.paragraph, []).append(text)
    return body + [" ".join(extra[p]) for p in sorted(extra)]


def given(stored: Mapping[str, str], found: Sequence[Closing]) -> list[Closing]:
    """The earned closings the file gives words for."""
    return [closing for closing in found if closing.key in stored]
