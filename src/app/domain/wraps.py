"""Year-end wraps' rules that need no I/O (decision 379, PRD 32).

An edition's switches are stored in ``wrap_editions.flags``; a switch the
edition leaves out takes its default here, so the stored object holds only
what the team changed. ``FLAG_DEFAULTS`` is the Dec 18 launch state: the
entry banner and email wait for their redraw, and the share page was archived
by the designer. Scene switches sit under ``scenes.{scene_key}.enabled``.

Status moves one way, ``draft → preview → live → archived``, with one step
back from preview to draft while the team is still checking. A live edition is
turned off with its ``enabled`` switch, never by moving it back.
"""

from __future__ import annotations

import copy
import datetime as dt
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from app.domain.enums import WrapKind, WrapStatus


class WrapRuleError(ValueError):
    """A wrap command the rules refuse; the message says why."""


#: The shape of an edition key and a scene key: lowercase letters, digits, _.
_SLUG = "[a-z0-9_]+"
#: An edition's key, e.g. ``mentor_2026``: it appears in URLs and the script.
EDITION_KEY_PATTERN = f"^{_SLUG}$"
_KEY = re.compile(EDITION_KEY_PATTERN)

#: Every on/off switch an edition has, and its launch default (PRD 32).
FLAG_DEFAULTS: Mapping[str, bool] = {
    "enabled": True,
    "entry_banner": False,
    "entry_email": False,
    "share_page": False,
    "carousel_download": True,
    "letter_download": True,
    "platform_wrap": True,
    "platform_public_link": True,
    "quizzes": True,
    "goals": True,
    "seal": True,
    "quotes": True,
    "music": True,
    "auto_advance": True,
}


@dataclass(frozen=True, slots=True)
class _Seconds:
    default: int
    low: int
    high: int


#: How long a scene shows before auto-advance moves on.
SLIDE_SECONDS = _Seconds(default=6, low=3, high=12)
SLIDE_SECONDS_FLAG = "slide_seconds"
SCENES = "scenes"
_SCENE_FLAG = re.compile(rf"^scenes\.({_SLUG})$")
_ON = {"on": True, "true": True, "off": False, "false": False}


def edition_key(value: str) -> str:
    """``value`` if it is a valid edition key, else refused."""
    if not _KEY.fullmatch(value):
        raise WrapRuleError(f"an edition key is lowercase letters, digits and _: {value!r}")
    return value


def scene_key(value: str) -> str:
    """``value`` as a scene key, case folded as ``parse_flag`` folds a scene
    switch, if it is shaped like one; else refused."""
    folded = value.strip().lower()
    if not _KEY.fullmatch(folded):
        raise WrapRuleError(f"a scene key is letters, digits and _: {value!r}")
    return folded


#: The years an edition may be for; the table's CHECK is rendered from it.
YEARS = range(2020, 2101)


def edition_year(value: int | str) -> int:
    """``value`` as an edition year, if the table allows it; else refused."""
    try:
        year = int(value)
    except ValueError:
        raise WrapRuleError(f"a year is a whole number, not {value!r}") from None
    if year not in YEARS:
        raise WrapRuleError(f"the year is {YEARS.start} to {YEARS.stop - 1}, not {year}")
    return year


def design_version(value: str) -> str:
    """``value`` as a design version, if it is not blank; else refused."""
    if not value.strip():
        raise WrapRuleError("a design version is needed, e.g. v2")
    return value.strip()


def check_edition(year: int, start: dt.datetime, end: dt.datetime, design: str) -> None:
    """Refuse an edition the table would: its year, an empty window, no design."""
    edition_year(year)
    design_version(design)
    if end <= start:
        raise WrapRuleError("the window must end after it starts")


def _on_off(name: str, value: str) -> bool:
    if value not in _ON:
        raise WrapRuleError(f"{name} takes on or off, not {value!r}")
    return _ON[value]


def parse_flag(assignment: str) -> tuple[str, bool | int]:
    """``name=value`` as the script takes it: an on/off switch, ``slide_seconds``
    or ``scenes.<scene_key>``. Names and words are case-insensitive."""
    name, sep, raw = assignment.partition("=")
    name, value = name.strip().lower(), raw.strip().lower()
    if not sep or not value:
        raise WrapRuleError(f"a switch is name=value, not {assignment!r}")
    if name in FLAG_DEFAULTS or _SCENE_FLAG.fullmatch(name):
        return name, _on_off(name, value)
    if name == SLIDE_SECONDS_FLAG:
        if not value.isdigit() or not SLIDE_SECONDS.low <= int(value) <= SLIDE_SECONDS.high:
            raise WrapRuleError(
                f"{name} is a whole number from {SLIDE_SECONDS.low} to {SLIDE_SECONDS.high}"
            )
        return name, int(value)
    raise WrapRuleError(f"no such switch: {name!r}")


def apply_flag(stored: Mapping[str, Any], name: str, value: bool | int) -> dict[str, Any]:
    """The stored flags with one parsed switch set; ``stored`` is not changed."""
    flags = copy.deepcopy(dict(stored))
    scene = _SCENE_FLAG.fullmatch(name)
    if scene:
        scenes = flags.get(SCENES)
        flags[SCENES] = scenes = dict(scenes) if isinstance(scenes, Mapping) else {}
        scenes[scene.group(1)] = {"enabled": value}
    else:
        flags[name] = value
    return flags


def effective_flags(stored: Mapping[str, Any]) -> dict[str, Any]:
    """Every switch's value: the stored one where set, else the default. A
    stored name the code no longer knows is dropped."""
    flags: dict[str, Any] = {}
    for name, default in FLAG_DEFAULTS.items():
        value = stored.get(name)
        flags[name] = value if isinstance(value, bool) else default
    seconds = stored.get(SLIDE_SECONDS_FLAG)
    valid = (
        isinstance(seconds, int)
        and not isinstance(seconds, bool)
        and SLIDE_SECONDS.low <= seconds <= SLIDE_SECONDS.high
    )
    flags[SLIDE_SECONDS_FLAG] = seconds if valid else SLIDE_SECONDS.default
    flags[SCENES] = _scenes(stored.get(SCENES))
    return flags


def _scenes(stored: Any) -> dict[str, dict[str, bool]]:
    """Only ``{scene_key: {"enabled": bool}}`` survives; anything else a hand
    edit left is dropped, so the scene keeps its default."""
    if not isinstance(stored, Mapping):
        return {}
    return {
        name: {"enabled": entry["enabled"]}
        for name, entry in stored.items()
        if isinstance(name, str)
        and _KEY.fullmatch(name)
        and isinstance(entry, Mapping)
        and isinstance(entry.get("enabled"), bool)
    }


#: Where each status may move (module docstring).
STATUS_MOVES: Mapping[WrapStatus, frozenset[WrapStatus]] = {
    WrapStatus.DRAFT: frozenset({WrapStatus.PREVIEW}),
    WrapStatus.PREVIEW: frozenset({WrapStatus.DRAFT, WrapStatus.LIVE}),
    WrapStatus.LIVE: frozenset({WrapStatus.ARCHIVED}),
    WrapStatus.ARCHIVED: frozenset(),
}


def check_move(current: WrapStatus, target: WrapStatus) -> None:
    """Refuse a status move the plan does not allow, staying put included."""
    if target not in STATUS_MOVES[current]:
        allowed = ", ".join(sorted(STATUS_MOVES[current])) or "nothing"
        raise WrapRuleError(f"{current} can move to {allowed}, not {target}")


#: The one path shape a wrap email may link to: the app's own, never another
#: origin (``//host``) or a scheme.
_INVITE_PATH = re.compile(r"^/(?!/)[A-Za-z0-9_\-./?=&%]*$")


def invite_path(value: str) -> str:
    """``value`` as a wrap email's link into the app; refused unless it is a
    path on the app's own origin."""
    if not _INVITE_PATH.fullmatch(value):
        raise WrapRuleError(f"{value!r} is not a path in the app, such as /wraps/platform_2026")
    return value


#: What each kind of edition's entry email needs on: the setting that shows
#: that kind at all, then the edition's own switches. The Platform wrap's
#: invitation and the letter's "your letter is ready" email (decision 379).
_ENTRY_EMAIL: Mapping[WrapKind, tuple[str, tuple[str, ...]]] = {
    WrapKind.PLATFORM: ("PLATFORM_WRAP_ENABLED", ("enabled", "platform_wrap", "entry_email")),
    WrapKind.MENTOR_LETTER: ("MENTOR_WRAP_ENABLED", ("enabled", "entry_email")),
}


def check_entry_email(
    kind: WrapKind,
    status: WrapStatus,
    flags: Mapping[str, Any],
    *,
    switched_on: bool,
    allow_preview: bool,
    production: bool,
) -> None:
    """Refuse an edition's entry email the rules do not allow, now or when a
    queued one is sent: unless its kind's setting (``switched_on``) and its
    switches in `_ENTRY_EMAIL` are on, and it is live, or in preview with
    ``allow_preview`` outside production, where only the team's test inboxes
    receive it."""
    setting, switches = _ENTRY_EMAIL[kind]
    if not switched_on:
        raise WrapRuleError(f"{setting} is off")
    off = [name for name in switches if not flags[name]]
    if off:
        raise WrapRuleError(f"the edition's {', '.join(off)} is off")
    if status is WrapStatus.LIVE:
        return
    if status is WrapStatus.PREVIEW and allow_preview and not production:
        return
    raise WrapRuleError(
        f"the edition is {status}: its email needs it live"
        + ("" if production else ", or in preview with --allow-preview")
    )
