"""The letter's closing sentences and its length (decision 379, owner 13 Dec).

The design's letters carry sentences only some mentors earn (owner, 13 and
15 Dec: the design's letter is the template, filled from the figures). **The words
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
from app.domain.wrap_badges import WrapDoc, day_badge
from app.domain.wrap_figures import LetterFigures, top_days, weekday_name

__all__ = [
    "BODY_MAX_WORDS",
    "CLOSING_KEYS",
    "CLOSING_ONLY",
    "CLOSING_PLACEHOLDERS",
    "DAY_PATTERN_FROM",
    "LATE_FROM_MONTH",
    "QUOTE_MAX_CHARS",
    "RETURNING_FROM",
    "Closing",
    "earned",
    "fitted",
    "words",
]

#: The letter body's limit, P.S. excluded: what the fixed-height card holds
#: (owner, 15 Dec: the Goodness card fits about 140 words in 19 lines).
BODY_MAX_WORDS = 140
#: The momentum sentence needs the year's busiest month from here (August,
#: where the Momentum Maker's period starts).
LATE_FROM_MONTH = 8
#: "{returning} of them came back for more" needs at least this many.
RETURNING_FROM = 3
#: A review quoted in a closing is at most this long.
QUOTE_MAX_CHARS = 160
#: The topic whose busy mentors helped mentees "put into words" who they are.
WORDS_TOPIC = "document-preparation"

#: Every closing the file may give words for, in reading order.
CLOSING_KEYS = (
    "founding",
    "day_monday",
    "day_midweek",
    "day_friday",
    "day_weekend",
    "day_tied",
    "day_one",
    "returning",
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
#: The names only a closing may hold, and the closings each may appear in:
#: a name in any other closing could not fill once that closing is earned.
CLOSING_ONLY: dict[str, frozenset[str]] = {
    "review_text": frozenset({"five_star_quote", "mentee_quote"}),
    "one_in": frozenset({"share"}),
    "archetype_name": frozenset({"recommend_named"}),
    "tied_days": frozenset({"day_tied"}),
    "day_name": frozenset({"day_one"}),
}
CLOSING_PLACEHOLDERS = frozenset(CLOSING_ONLY)
#: Under this many sessions the week shows no pattern: a day sentence there
#: is new (owner, 17 Dec) and goes first, so it never pushes out approved words.
DAY_PATTERN_FROM = 3

#: Where each goes: 1 and 2 extend the PM's second and third paragraphs; the
#: rest are new paragraphs after the PM's, in this order (the design's P4, P5
#: and the last).
_PARAGRAPH = {
    "founding": 1,
    "day_monday": 2,
    "day_midweek": 2,
    "day_friday": 2,
    "day_weekend": 2,
    "day_tied": 2,
    "day_one": 2,
    "returning": 2,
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
    "day_monday": 2,
    "day_midweek": 2,
    "day_friday": 2,
    "day_weekend": 2,
    "day_tied": 0,
    "day_one": 0,
    "returning": 3,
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
#: The day stamp names the part of the week; with one day clearly ahead and
#: more than one session, its sentence says the same.
_DAY = {
    "week_opener": "day_monday",
    "midweek_mvp": "day_midweek",
    "friday_finisher": "day_friday",
    "weekend_hero": "day_weekend",
}
_NUMBER_WORDS = ("", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten")


@dataclass(frozen=True, slots=True)
class Closing:
    """One sentence this mentor earns, and what only it fills."""

    key: str
    values: dict[str, str] = field(default_factory=dict)
    #: Dropped before any other when the body runs over.
    first_to_go: bool = False

    @property
    def paragraph(self) -> int:
        return _PARAGRAPH[self.key]

    @property
    def drop(self) -> int:
        return 0 if self.first_to_go else _DROP[self.key]


def words(text: str) -> int:
    return len(text.split())


def _short(text: str) -> bool:
    return len(text) <= QUOTE_MAX_CHARS


def _one_line(text: str) -> str:
    """A review as one line: a quote sits inside a paragraph."""
    return " ".join(text.split())


def _review_lines(figures: LetterFigures) -> list[Closing]:
    """The five-star sentence from the all-ratings aggregate, never from the
    written reviews alone, and only when every rating is the top one (not a
    mean that rounds to 5.0); else the newest short written review."""
    rating, written = figures.rating, figures.reviews
    if rating is not None and rating.all_top:
        if rating.count == 1:
            only = written[0] if len(written) == 1 and written[0].stars == 5.0 else None
            if only is not None and _short(_one_line(only.text)):
                return [Closing("five_star_quote", {"review_text": _one_line(only.text)})]
            return [Closing("five_star_one")]
        return [Closing("five_star_all")]
    if written and _short(_one_line(written[0].text)):
        return [Closing("mentee_quote", {"review_text": _one_line(written[0].text)})]
    return []


def _one_in(share_pct: float | None) -> str | None:
    """The share page's "one in every N minutes", or ``None`` under 2."""
    if share_pct is None or share_pct <= 0:
        return None
    n = max(1, whole(100 / share_pct))
    if n < 2:
        return None
    return _NUMBER_WORDS[n] if n <= 10 else f"{n:,}"


def _days(days: Sequence[int], *, many: bool) -> str:
    """``days`` (ISO weekdays) as words: "Saturdays and Wednesdays", or
    "a Sunday and a Wednesday" when each came once."""
    names = [f"{weekday_name(d)}s" if many else f"a {weekday_name(d)}" for d in days]
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _day_line(figures: LetterFigures, stamps: set[str]) -> Closing | None:
    """The day sentence (owner, 17 Dec). One session: that day, without the
    count. Days tied for the most across two stamps: each of them, the
    stamp's day first, since "much of it came" on one would not be true.
    Else the stamp's own, as for nine Saturdays and nine Sundays."""
    if not figures.sessions:
        return None
    if figures.sessions == 1:
        return Closing("day_one", {"day_name": weekday_name(figures.favourite_day)})
    tied = top_days(figures.weekdays)
    if len({day_badge(day).key for day in tied}) > 1:
        first = figures.favourite_day
        order = [first, *sorted(tied - {first})]
        return Closing("day_tied", {"tied_days": _days(order, many=max(figures.weekdays) > 1)})
    key = next((_DAY[stamp] for stamp in _DAY if stamp in stamps), None)
    if key is None:
        return None
    return Closing(key, first_to_go=figures.sessions < DAY_PATTERN_FROM)


def earned(figures: LetterFigures, doc: WrapDoc) -> list[Closing]:
    """Every closing this mentor's year earns, in reading order."""
    stamps = {badge.key for badge in doc.stamps}
    found: list[Closing] = []
    if "founding_mentor" in stamps:
        found.append(Closing("founding"))
    day = _day_line(figures, stamps)
    if day is not None:
        found.append(day)
    if figures.returning >= RETURNING_FROM:
        found.append(Closing("returning"))
    top = figures.top_topic
    if doc.tier == "active" and top is not None and top.key == WORDS_TOPIC:
        found.append(Closing("put_into_words"))
    # "Saved the strongest months for last" says the peak came late, which the
    # stamp (most sessions in Aug-Dec) does not promise (owner, 15 Dec).
    if "momentum_maker" in stamps and figures.busiest_month >= LATE_FROM_MONTH:
        found.append(Closing("momentum"))
    found += _review_lines(figures)
    # The design's P5 is the active letter's, and its two sentences a pair.
    one_in = _one_in(figures.share_pct) if doc.tier == "active" else None
    if one_in is not None:
        found += [Closing("share", {"one_in": one_in}), Closing("anchor")]
    archetype = doc.archetype
    if archetype is not None:
        # "The Wordsmith" reads "We call Goodness the Wordsmith".
        name = archetype.name[0].lower() + archetype.name[1:]
        found.append(Closing("recommend_named", {"archetype_name": name}))
    else:
        found.append(Closing("recommend"))
    return found


def fitted(
    paragraphs: Sequence[str],
    sentences: Sequence[tuple[Closing, str]],
    limit: int,
    *,
    reserved: int = 0,
) -> list[str]:
    """The PM's ``paragraphs`` with the filled ``sentences`` placed, dropping
    closings (lowest `Closing.drop` first, the later on a tie) until the whole
    body, ``reserved`` words of the caller's own included, is within ``limit``
    words or none is left."""
    kept = list(sentences)
    total = reserved + sum(words(p) for p in paragraphs) + sum(words(t) for _, t in kept)
    while kept and total > limit:
        order = sorted(range(len(kept)), key=lambda i: (kept[i][0].drop, -i))
        _, text = kept.pop(order[0])
        total -= words(text)
    body = list(paragraphs)
    extra: dict[int, list[str]] = {}
    for closing, text in kept:
        if closing.paragraph in (1, 2) and len(body) > closing.paragraph:
            body[closing.paragraph] = f"{body[closing.paragraph]} {text}"
        else:
            extra.setdefault(closing.paragraph, []).append(text)
    return body + [" ".join(extra[p]) for p in sorted(extra)]


def given(stored: Mapping[str, str], found: Sequence[Closing]) -> list[Closing]:
    """The earned closings the file gives words for."""
    return [closing for closing in found if closing.key in stored]
