"""The words of a mentor's letter: the PM's content file, checked, and filled
in with the mentor's figures (decision 379, PRD 32 "Content file").

**The file.** One per edition: ``edition``, ``content_version``,
``defaults``, ``mentors`` (one entry per mentor, by ``mentor_id``) and
``platform`` (the Platform wrap's words). A mentor entry's keys win over
``defaults``, key by key; within ``comparison``, ``quiz_minutes``,
``goals_start`` and ``goals_step`` field by field. What neither gives is
worked out from the figures when the letter is read (founder, 10 Dec): the
quiz from the real minutes, the comparison unit by minutes, the goals at this
year plus 20%. A mentor's optional ``personal_line`` becomes the third paragraph.

**No archetype and no stamps** (owner, 12 Dec): the server computes both
from the year and their words are the designer's fixed copy
(`wrap_badges`), so a file still naming them is refused for an unknown key
rather than silently ignored. Rows loaded before keep them and are never
read for them.

**Refused whole, with every reason at once**, so the PM fixes one file in one
pass: an unknown key; a required key missing after defaults (``letter``,
``ps``, ``carousel_post``, ``banner_body``, ``comparison.closing``, since the
letter has nowhere to fall back to); a malformed value; more than four
quotes; an unknown placeholder, or a ``{goals.*}`` one outside ``ps``; a quiz that is not
``min <= start <= max``. The audience and review checks need the database and
are `infra.db.wrap_content`'s.

**Closings** (owner, 13 Dec): ``closings`` names the words of the design's
closing sentences, key by key (`wrap_closings.CLOSING_KEYS`); the server
decides which this mentor earns and keeps the body within
`wrap_closings.BODY_MAX_WORDS`. Their own placeholders (``{review_text}``,
``{one_in}``, ``{archetype_name}``) are refused anywhere else.

**Placeholders are matched, never evaluated.** A brace pair must hold exactly
one known name; text is never passed to ``str.format``, so a file cannot reach
an attribute. Everything is filled on the server: the frontend never fills one.
"""

from __future__ import annotations

import calendar
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from app.domain.wrap_badges import WrapDoc
from app.domain.wrap_closings import (
    BODY_MAX_WORDS,
    CLOSING_KEYS,
    CLOSING_ONLY,
    CLOSING_PLACEHOLDERS,
    earned,
    fitted,
    given,
    words,
)
from app.domain.wrap_figures import (
    CLASS_PERIOD_MINUTES,
    GOAL_LIMITS,
    GOAL_STEPS,
    LECTURE_MINUTES,
    GoalValues,
    LetterFigures,
    clear_favourite_day,
    comparison,
    goal_starts,
    minutes_quiz,
    weekday_name,
)

__all__ = [
    "MAX_PLATFORM_QUOTES",
    "MAX_QUOTES",
    "MAX_SHIPPED",
    "PLACEHOLDERS",
    "ContentError",
    "ContentFile",
    "FillError",
    "LetterValues",
    "check_quiz",
    "fill",
    "letter_content",
    "over_limit",
    "parse_file",
    "placeholders_in",
    "ps_line",
]


class ContentError(ValueError):
    """The file is refused; ``problems`` lists every reason."""

    def __init__(self, problems: Sequence[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = list(problems)


#: Every name a brace pair may hold (PRD 32). ``goals.*`` only in ``ps``.
GOAL_PLACEHOLDERS = frozenset(
    {
        "goals.mentees",
        "goals.hours",
        "goals.sessions",
        "goals.students_noun",
        "goals.sessions_noun",
    }
)
PLACEHOLDERS = frozenset(
    {
        "first_name",
        "minutes",
        "sessions",
        "mentees",
        "students_noun",
        "sessions_noun",
        "returning",
        "share_pct",
        "busiest_month",
        "favourite_day",
        "favourite_day_pct",
        "active_months",
        "member_since_month_year",
        "comparison_count",
        "comparison_unit",
        "rating",
        "profile_link",
    }
    | GOAL_PLACEHOLDERS
)
_BRACED = re.compile(r"\{([^{}]*)\}")
_STRAY = re.compile(r"[{}]")

MAX_QUOTES = 4
#: The Platform wrap's Voices and Shipped scenes hold at most this many
#: (frontend, 11 Dec); a file naming more is refused, as a letter's is.
MAX_PLATFORM_QUOTES = 3
MAX_SHIPPED = 10
#: The comparison unit's words, (one, many), when neither the file nor its
#: defaults name one; the tier picks the unit (`comparison`). A label the file
#: names is used as written, whatever the count.
UNIT_LABELS = {
    LECTURE_MINUTES: ("university lecture", "university lectures"),
    CLASS_PERIOD_MINUTES: ("class period", "class periods"),
}

_TEXT_KEYS = ("personal_line", "carousel_post", "banner_body", "ps")
_OBJECT_KEYS = ("comparison", "quiz_minutes", "goals_start", "goals_step", "closings")
#: What ``defaults`` may hold.
DEFAULT_KEYS = frozenset({"letter", "carousel_post", "banner_body", "ps", *_OBJECT_KEYS})
#: What a mentor entry may hold.
ENTRY_KEYS = DEFAULT_KEYS | {
    "mentor_id",
    "personal_line",
    "quote_review_ids",
    "carousel_quote_review_id",
}
REQUIRED = ("letter", "ps", "carousel_post", "banner_body")
FILE_KEYS = frozenset({"edition", "content_version", "defaults", "mentors", "platform"})
PLATFORM_KEYS = frozenset(
    {"wins", "wins_line", "shipped", "shipped_period", "journeys_line", "quote_review_ids"}
)
#: The Platform wrap's words as shown, never filled: no placeholder.
PLATFORM_TEXT_KEYS = ("wins_line", "shipped_period", "journeys_line")
_FIELDS = {
    "comparison": ((), ("unit_label", "unit_minutes", "closing")),
    "quiz_minutes": ((), ("min", "max", "step", "start", "tolerance")),
    "goals_start": ((), ("mentees", "hours", "sessions")),
    "goals_step": ((), ("mentees", "hours", "sessions")),
    "closings": ((), CLOSING_KEYS),
}


@dataclass(frozen=True, slots=True)
class ContentFile:
    """A checked file: what is stored, per mentor and for the edition."""

    content_version: str
    #: Each mentor's entry merged over the defaults, ready to store.
    mentors: dict[UUID, dict[str, Any]]
    #: ``{"defaults": ..., "platform": ...}`` for ``wrap_editions.content``.
    edition: dict[str, Any]

    def review_ids(self, mentor: UUID) -> list[UUID]:
        """Every review the mentor's entry quotes, in the PM's order; the
        carousel's quote is one of them."""
        return [UUID(r) for r in self.mentors[mentor].get("quote_review_ids", [])]

    def platform_review_ids(self) -> list[UUID]:
        return [UUID(r) for r in self.edition.get("platform", {}).get("quote_review_ids", [])]


class _Problems:
    def __init__(self) -> None:
        self.found: list[str] = []

    def add(self, where: str, problem: str) -> None:
        self.found.append(f"{where}: {problem}")


def placeholders_in(text: str) -> list[str]:
    """The names ``text``'s brace pairs hold, in order."""
    return _BRACED.findall(text)


def _check_text(
    value: Any, where: str, problems: _Problems, *, goals: bool = False, closing: str = ""
) -> None:
    if not isinstance(value, str) or not value.strip():
        problems.add(where, "must be non-empty text")
        return
    for name in placeholders_in(value):
        if name in CLOSING_ONLY and closing not in CLOSING_ONLY[name]:
            allowed = ", ".join(sorted(CLOSING_ONLY[name]))
            problems.add(where, f"{{{name}}} is only for closings: {allowed}")
        elif name not in PLACEHOLDERS and name not in CLOSING_PLACEHOLDERS:
            problems.add(where, f"unknown placeholder {{{name}}}")
        elif name in GOAL_PLACEHOLDERS and not goals:
            problems.add(where, f"{{{name}}} is only for ps, once goals are set")
    if _STRAY.search(_BRACED.sub("", value)):
        problems.add(where, "a { or } without its pair")


def _check_plain(value: Any, where: str, problems: _Problems) -> None:
    """Shown as written: non-empty text, and no placeholder, since nothing fills it."""
    if not isinstance(value, str) or not value.strip():
        problems.add(where, "must be non-empty text")
    elif _STRAY.search(value):
        problems.add(where, "is shown as written, so it takes no { or }")


def _check_fields(
    value: Any, kind: str, where: str, problems: _Problems, *, require: bool = True
) -> None:
    required, optional = _FIELDS[kind]
    if not isinstance(value, Mapping):
        problems.add(where, "must be a mapping")
        return
    for key in value:
        if key not in required and key not in optional:
            problems.add(where, f"unknown key {key!r}")
    if require:
        for key in required:
            if key not in value:
                problems.add(where, f"missing {key!r}")


def _check_number(value: Any, where: str, problems: _Problems, *, nullable: bool) -> None:
    if value is None and nullable:
        return
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        problems.add(where, "must be a whole number, 0 or more")


def _check_uuid(value: Any, where: str, problems: _Problems) -> None:
    try:
        UUID(str(value))
    except ValueError:
        problems.add(where, f"not an id: {value!r}")


def _check_entry(entry: Mapping[str, Any], where: str, problems: _Problems) -> None:
    """Every key ``entry`` gives, checked; absence is checked after merging."""
    for key, value in entry.items():
        at = f"{where}.{key}"
        if key == "letter":
            if not isinstance(value, list) or not value:
                problems.add(at, "must be a list of paragraphs")
            else:
                for i, paragraph in enumerate(value):
                    _check_text(paragraph, f"{at}[{i}]", problems)
        elif key in _TEXT_KEYS:
            _check_text(value, at, problems, goals=key == "ps")
        elif key == "closings":
            _check_fields(value, key, at, problems, require=False)
            if isinstance(value, Mapping):
                for name, sentence in value.items():
                    if name in CLOSING_KEYS:
                        _check_text(sentence, f"{at}.{name}", problems, closing=name)
        elif key in ("comparison", "quiz_minutes", "goals_start", "goals_step"):
            _check_fields(value, key, at, problems, require=False)
            if isinstance(value, Mapping):
                for field, number in value.items():
                    if field == "closing":
                        _check_text(number, f"{at}.closing", problems)
                    elif field == "unit_label":
                        _check_text(number, f"{at}.unit_label", problems)
                    elif field in _FIELDS[key][1]:
                        _check_number(
                            number, f"{at}.{field}", problems, nullable=key == "goals_start"
                        )
                for field in ("mentees", "hours", "sessions"):
                    number = value.get(field)
                    if not isinstance(number, int) or isinstance(number, bool):
                        continue
                    low, high = getattr(GOAL_LIMITS, field)
                    if key == "goals_start" and not low <= number <= high:
                        problems.add(f"{at}.{field}", f"must be {low} to {high}")
                    if key == "goals_step" and not 1 <= number <= high - low:
                        problems.add(f"{at}.{field}", f"must be 1 to {high - low}")
                if key == "comparison" and ("unit_label" in value) != ("unit_minutes" in value):
                    problems.add(at, "unit_label and unit_minutes go together")
                if key == "comparison" and value.get("unit_minutes") == 0:
                    problems.add(f"{at}.unit_minutes", "must be more than 0")
        elif key == "quote_review_ids":
            _check_quote_ids(value, MAX_QUOTES, at, problems)
        elif key in ("carousel_quote_review_id", "mentor_id"):
            _check_uuid(value, at, problems)


def _check_quote_ids(values: Any, cap: int, where: str, problems: _Problems) -> None:
    """A list of at most ``cap`` review ids, each well formed and none twice:
    the one rule for a letter's quotes and the Platform wrap's."""
    if not isinstance(values, list):
        problems.add(where, "must be a list of review ids")
        return
    for review in values:
        _check_uuid(review, where, problems)
    if len(values) > cap:
        problems.add(where, f"at most {cap} quotes")
    named = _ids(values)
    if len(set(named)) != len(named):
        problems.add(where, "a quote is named twice")


def _merged(defaults: Mapping[str, Any], entry: Mapping[str, Any]) -> dict[str, Any]:
    """``entry`` over ``defaults``: key by key, and field by field within the
    four number objects."""
    merged = dict(defaults)
    for key, value in entry.items():
        if key in _OBJECT_KEYS and isinstance(value, Mapping):
            base = merged.get(key)
            merged[key] = {**(base if isinstance(base, Mapping) else {}), **value}
        else:
            merged[key] = value
    return merged


def _ids(values: Any) -> list[UUID]:
    """The well-formed ids among ``values``, normalised; the malformed ones
    are reported by `_check_uuid`."""
    found = []
    for value in values if isinstance(values, list) else []:
        try:
            found.append(UUID(str(value)))
        except ValueError:
            continue
    return found


def _json_ready(entry: Mapping[str, Any]) -> dict[str, Any]:
    ready = dict(entry)
    ready.pop("mentor_id", None)
    if "quote_review_ids" in ready:
        ready["quote_review_ids"] = [str(UUID(str(r))) for r in ready["quote_review_ids"]]
    if "carousel_quote_review_id" in ready:
        ready["carousel_quote_review_id"] = str(UUID(str(ready["carousel_quote_review_id"])))
    return ready


def parse_file(raw: Any, *, edition: str) -> ContentFile:
    """The file's mentors and edition words, checked; `ContentError` with
    every problem if anything is wrong."""
    problems = _Problems()
    if not isinstance(raw, Mapping):
        raise ContentError(["the file must be a mapping"])
    for key in raw:
        if key not in FILE_KEYS:
            problems.add("file", f"unknown key {key!r}")
    if raw.get("edition") != edition:
        problems.add("edition", f"must be {edition!r}, the edition being loaded")
    version = raw.get("content_version")
    if isinstance(version, bool) or not isinstance(version, int | str) or not str(version).strip():
        problems.add("content_version", "must be a number or text")
    defaults = raw.get("defaults") or {}
    if not isinstance(defaults, Mapping):
        problems.add("defaults", "must be a mapping")
        defaults = {}
    for key in defaults:
        if key not in DEFAULT_KEYS:
            problems.add("defaults", f"unknown key {key!r}")
    _check_entry({k: v for k, v in defaults.items() if k in DEFAULT_KEYS}, "defaults", problems)

    mentors: dict[UUID, dict[str, Any]] = {}
    entries = raw.get("mentors") or []
    if not isinstance(entries, list):
        problems.add("mentors", "must be a list")
        entries = []
    for i, entry in enumerate(entries):
        where = f"mentors[{i}]"
        if not isinstance(entry, Mapping):
            problems.add(where, "must be a mapping")
            continue
        for key in entry:
            if key not in ENTRY_KEYS:
                problems.add(where, f"unknown key {key!r}")
        known = {k: v for k, v in entry.items() if k in ENTRY_KEYS}
        _check_entry(known, where, problems)
        try:
            mentor = UUID(str(entry.get("mentor_id")))
        except ValueError:
            problems.add(where, "mentor_id is missing or not an id")
            continue
        where = f"mentor {mentor}"
        if mentor in mentors:
            problems.add(where, "appears twice")
        merged = _merged({k: v for k, v in defaults.items() if k in DEFAULT_KEYS}, known)
        for key in REQUIRED:
            if key not in merged:
                problems.add(where, f"missing {key!r}, and defaults do not give it")
        closing = merged.get("comparison", {})
        if not isinstance(closing, Mapping) or "closing" not in closing:
            problems.add(where, "missing comparison.closing, and defaults do not give it")
        named = _ids(merged.get("quote_review_ids"))
        carousel = _ids([merged.get("carousel_quote_review_id")])
        if merged.get("carousel_quote_review_id") is not None and not set(carousel) <= set(named):
            problems.add(where, "carousel_quote_review_id must be one of quote_review_ids")
        mentors[mentor] = merged

    platform = raw.get("platform") or {}
    if not isinstance(platform, Mapping):
        problems.add("platform", "must be a mapping")
        platform = {}
    for key in platform:
        if key not in PLATFORM_KEYS:
            problems.add("platform", f"unknown key {key!r}")
    platform_quotes = platform.get("quote_review_ids") or []
    _check_quote_ids(platform_quotes, MAX_PLATFORM_QUOTES, "platform.quote_review_ids", problems)
    if "wins" in platform:
        _check_number(platform["wins"], "platform.wins", problems, nullable=False)
    for key in PLATFORM_TEXT_KEYS:
        if key in platform:
            _check_plain(platform[key], f"platform.{key}", problems)
    shipped = platform.get("shipped", [])
    if isinstance(shipped, list) and len(shipped) > MAX_SHIPPED:
        problems.add("platform.shipped", f"at most {MAX_SHIPPED} items")
    if not isinstance(shipped, list) or not all(
        isinstance(item, Mapping)
        and set(item) == {"icon", "name"}
        and all(isinstance(v, str) and v.strip() for v in item.values())
        for item in shipped
    ):
        problems.add("platform.shipped", "must be a list of {icon, name} text pairs")

    if problems.found:
        raise ContentError(problems.found)
    mentors = {mentor: _json_ready(entry) for mentor, entry in mentors.items()}
    edition_words = {
        "defaults": dict(defaults),
        "platform": {**platform, "quote_review_ids": [str(r) for r in _ids(platform_quotes)]},
    }
    if not platform:
        edition_words.pop("platform")
    return ContentFile(content_version=str(version), mentors=mentors, edition=edition_words)


# --------------------------------------------------------------------------
# Filling it in
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LetterValues:
    """What a placeholder can name, for one mentor, before any goals."""

    first_name: str
    figures: LetterFigures
    #: ``YYYY-MM`` of when they began mentoring (first approval), in their own
    #: time zone.
    member_since: tuple[int, int]
    profile_link: str
    #: What the server computed for the letter: the closings read its
    #: archetype and stamps.
    doc: WrapDoc


def _noun(count: int, one: str) -> str:
    """``one`` at 1, else its plural (owner, 15 Dec: "1 sessions" reads
    machine-made). Only regular nouns are passed."""
    return one if count == 1 else f"{one}s"


def _number(value: int) -> str:
    return f"{value:,}"


def _values(
    letter: LetterValues, compared: Mapping[str, Any], goals: GoalValues | None
) -> dict[str, str | None]:
    f = letter.figures
    year, month = letter.member_since
    # A tie names no single favourite, so words naming one cannot fill; the
    # day_tied closing names every tied day instead.
    named = clear_favourite_day(f.weekdays)
    values: dict[str, str | None] = {
        "first_name": letter.first_name,
        "minutes": _number(f.minutes),
        "sessions": _number(f.sessions),
        "mentees": _number(f.mentees),
        # "1 student", "2 students": each noun agrees with its count.
        "students_noun": _noun(f.mentees, "student"),
        "sessions_noun": _noun(f.sessions, "session"),
        "returning": _number(f.returning),
        "share_pct": None if f.share_pct is None else f"{f.share_pct:g}",
        "busiest_month": calendar.month_name[f.busiest_month],
        "favourite_day": weekday_name(f.favourite_day) if named else None,
        "favourite_day_pct": str(f.favourite_day_pct) if named else None,
        "active_months": str(f.active_months),
        "member_since_month_year": f"{calendar.month_name[month]} {year}",
        "comparison_count": _number(compared["count"]),
        "comparison_unit": compared["unit_label"],
        "rating": None if f.rating is None else f"{f.rating.value:g}",
        "profile_link": letter.profile_link,
    }
    if goals is not None:
        values |= {
            "goals.mentees": _number(goals.mentees),
            "goals.hours": _number(goals.hours),
            "goals.sessions": _number(goals.sessions),
            "goals.students_noun": _noun(goals.mentees, "student"),
            "goals.sessions_noun": _noun(goals.sessions, "session"),
        }
    return values


class FillError(ValueError):
    """A placeholder names a figure this mentor does not have."""


def fill(text: str, values: Mapping[str, str | None]) -> str:
    """``text`` with every placeholder replaced; `FillError` when one names a
    figure that is hidden for this mentor, or is not known here."""

    def one(match: re.Match[str]) -> str:
        value = values.get(match.group(1))
        if value is None:
            raise FillError(f"{{{match.group(1)}}} has no value for this mentor")
        return value

    return _BRACED.sub(one, text)


def check_quiz(quiz: Mapping[str, int], minutes: int) -> None:
    """``min <= start <= max``, a step above 0, and the real ``minutes``
    inside the range, so the right answer can be picked; else `FillError`."""
    if not quiz["min"] <= quiz["start"] <= quiz["max"] or quiz["step"] <= 0:
        raise FillError(f"the minutes quiz must have min <= start <= max and a step: {quiz}")
    if not quiz["min"] <= minutes <= quiz["max"]:
        raise FillError(f"the minutes quiz must include the real {minutes} minutes: {quiz}")


def _comparison(stored: Mapping[str, Any], letter: LetterValues) -> dict[str, Any]:
    given = stored.get("unit_minutes")
    compared = comparison(
        letter.figures.minutes,
        active=letter.doc.tier == "active",
        unit=None if given is None else int(given),
    )
    one, many = UNIT_LABELS.get(compared.unit_minutes, (None, None))
    label = stored.get("unit_label") or (one if compared.count == 1 else many)
    return {"unit_label": label, "unit_minutes": compared.unit_minutes, "count": compared.count}


def _goals(stored: Mapping[str, Any], figures: LetterFigures) -> dict[str, Any]:
    computed = goal_starts(
        mentees=figures.mentees, minutes=figures.minutes, sessions=figures.sessions
    )
    given = stored.get("goals_start") or {}
    steps = stored.get("goals_step") or {}
    fields = ("mentees", "hours", "sessions")
    return {
        "start": {
            f: given[f] if given.get(f) is not None else getattr(computed, f) for f in fields
        },
        "step": {f: int(steps.get(f, getattr(GOAL_STEPS, f))) for f in fields},
        "limits": {f: list(getattr(GOAL_LIMITS, f)) for f in fields},
    }


def letter_content(
    stored: Mapping[str, Any], letter: LetterValues, quotes: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """The letter's ``content``, every placeholder filled (contract
    ``WireWrapContent``). ``quotes`` are the chosen reviews already read, in
    the PM's order; ``carousel_quote_review_id`` names the one carousel page 7
    shows, which is always among them. `FillError` when the words name a hidden figure or
    the quiz is out of order."""
    f = letter.figures
    compared = _comparison(stored.get("comparison", {}), letter)
    values = _values(letter, compared, None)
    closings = stored.get("closings", {})
    sentences = [
        (closing, fill(closings[closing.key], {**values, **closing.values}))
        for closing in given(closings, earned(f, letter.doc))
    ]
    paragraphs = _with_personal_line(
        stored,
        values,
        lambda reserved: fitted(
            _paragraphs(stored, values), sentences, BODY_MAX_WORDS, reserved=reserved
        ),
    )
    quiz = {**_quiz_defaults(f.minutes), **stored.get("quiz_minutes", {})}
    check_quiz(quiz, f.minutes)
    return {
        "letter": paragraphs,
        "body_max_words": BODY_MAX_WORDS,
        "comparison": {**compared, "closing": fill(stored["comparison"]["closing"], values)},
        "quiz_minutes": quiz,
        "goals": _goals(stored, f),
        "carousel_post": fill(stored["carousel_post"], values),
        "banner_body": fill(stored["banner_body"], values),
        "quotes": list(quotes),
        "carousel_quote_review_id": _served(stored.get("carousel_quote_review_id"), quotes),
    }


def _paragraphs(stored: Mapping[str, Any], values: Mapping[str, str | None]) -> list[str]:
    """The PM's paragraphs, filled."""
    return [fill(p, values) for p in stored["letter"]]


def _with_personal_line(
    stored: Mapping[str, Any],
    values: Mapping[str, str | None],
    body: Callable[[int], list[str]],
) -> list[str]:
    """``body`` (given the personal line's word count to leave room for) with
    the personal line, when the file gives one, the third paragraph. It goes
    in after the closings are placed, so theirs extend the PM's paragraphs."""
    line = fill(stored["personal_line"], values) if "personal_line" in stored else None
    paragraphs = body(0 if line is None else words(line))
    if line is not None:
        paragraphs.insert(2, line)
    return paragraphs


def over_limit(stored: Mapping[str, Any], letter: LetterValues) -> int | None:
    """The word count of the PM's own paragraphs when they run over
    `BODY_MAX_WORDS` by themselves, which no dropped closing can fix; else
    ``None``. `FillError` as `letter_content`."""
    compared = _comparison(stored.get("comparison", {}), letter)
    values = _values(letter, compared, None)
    own = _with_personal_line(stored, values, lambda _: _paragraphs(stored, values))
    count = sum(words(p) for p in own)
    return count if count > BODY_MAX_WORDS else None


def _quiz_defaults(minutes: int) -> dict[str, int]:
    quiz = minutes_quiz(minutes)
    return {
        "min": quiz.min,
        "max": quiz.max,
        "step": quiz.step,
        "start": quiz.start,
        "tolerance": quiz.tolerance,
    }


def _served(review: str | None, quotes: Sequence[Mapping[str, Any]]) -> str | None:
    """The carousel's quote, while it is among the quotes served: one taken
    down since, or every quote switched off, leaves the page without one."""
    return review if any(quote["review_id"] == review for quote in quotes) else None


def ps_line(stored: Mapping[str, Any], letter: LetterValues, goals: GoalValues) -> str:
    """The letter's P.S., once the mentor has set their 2027 goals."""
    compared = _comparison(stored.get("comparison", {}), letter)
    return fill(stored["ps"], _values(letter, compared, goals))
