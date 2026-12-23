"""What `test_template_registry.py` shares with other test modules."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

DOC = Path(__file__).resolve().parents[3] / "docs" / "loops-template-variables.md"


_ROW = re.compile(r"^\| `([a-z_]+)` \|[^|]*\| ([^|]+) \|[^|]*\| ([^|]+) \|")


_SAME_AS = re.compile(r"^as `([a-z_]+)`$")


@dataclass(frozen=True)
class Row:
    member: str
    template_id: str
    variables: tuple[str, ...]


def _section() -> str:
    text = DOC.read_text(encoding="utf-8")
    section = text[text.index("## Template registry") :]
    return section[: section.index("\n### ")]


def rows() -> list[Row]:
    """Every registry row, in order, duplicates kept so they can be caught."""
    raw: list[tuple[str, str, str]] = []
    for line in _section().splitlines():
        found = _ROW.match(line)
        if found:
            raw.append((found.group(1), found.group(2).strip().strip("`*"), found.group(3).strip()))
    declared = {member: cell for member, _, cell in raw}

    def names(cell: str) -> tuple[str, ...]:
        same = _SAME_AS.match(cell)
        if same:
            return names(declared[same.group(1)])
        if cell == "—":
            return ()
        return tuple(name.strip().strip("`") for name in cell.split(","))

    return [Row(member, template_id, names(cell)) for member, template_id, cell in raw]


def live_variables() -> dict[str, tuple[str, ...]]:
    """What each mapped template declares, as the registry records it."""
    return {row.member: row.variables for row in rows() if row.template_id != "NEEDED"}
