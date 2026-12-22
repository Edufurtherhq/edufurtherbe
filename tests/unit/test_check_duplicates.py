"""The duplicate check: one rule, one representation (non-negotiable 8)."""

from __future__ import annotations

from importlib import import_module
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]

ENUMS = '''
from enum import StrEnum


class Colour(StrEnum):
    """A test vocabulary."""

    RED = "red"
    GREEN = "green"
    BLUE = "blue"


class Lonely(StrEnum):
    ONLY = "only"
'''

BODY = """
    found = lookup.get(key)
    if found is None:
        message = f"missing {key}"
        raise LookupError(message)
    return found
"""


check = import_module("scripts.check_duplicates")


def a_tree(root: Path, files: dict[str, str]) -> Path:
    for rel, text in {"src/app/domain/enums.py": ENUMS, **files}.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (root / "scripts").mkdir(exist_ok=True)
    return root


def found(root: Path) -> list[tuple[str, int]]:
    return [(copy.path.as_posix(), copy.line) for copy in check.copies(root)]


def test_the_repository_has_no_copies() -> None:
    assert check.copies(PROJECT_ROOT) == []


def test_a_vocabulary_typed_out_is_a_copy(tmp_path: Path) -> None:
    root = a_tree(tmp_path, {"src/app/x.py": 'WARM = ("red", "green")\n'})

    [copy] = check.copies(root)

    assert (copy.path.as_posix(), copy.line) == ("src/app/x.py", 1)
    assert "Colour" in copy.what


def test_a_literal_annotation_and_a_set_are_copies_too(tmp_path: Path) -> None:
    root = a_tree(
        tmp_path,
        {
            "src/app/x.py": (
                "from typing import Literal\n"
                'Warm = Literal["red", "blue"]\n'
                'def f(v: str) -> bool:\n    return v in {"green", "blue"}\n'
            ),
            "scripts/y.py": 'COLOURS = ["red", "green", "blue"]\n',
        },
    )

    assert found(root) == [("scripts/y.py", 1), ("src/app/x.py", 2), ("src/app/x.py", 4)]


def test_an_enum_outside_the_enum_module_is_a_vocabulary_too(tmp_path: Path) -> None:
    root = a_tree(
        tmp_path,
        {
            "src/app/domain/chats.py": (
                "from enum import StrEnum\n\n\nclass Side(StrEnum):\n"
                '    LEFT = "left"\n    RIGHT = "right"\n'
            ),
            "src/app/x.py": 'SIDES = ("left", "right")\n',
        },
    )

    [copy] = check.copies(root)

    assert copy.path.as_posix() == "src/app/x.py" and "Side" in copy.what


def test_one_value_or_a_mixed_list_is_not_a_vocabulary(tmp_path: Path) -> None:
    root = a_tree(
        tmp_path,
        {
            "src/app/x.py": (
                'ONE = ("red",)\nMIXED = ("red", "purple")\nSOLO = ("only", "only")\n'
                'ORDER = ("asc", "desc")\n'
            )
        },
    )

    assert found(root) == []


def test_the_enum_module_and_migrations_and_tests_are_not_scanned(tmp_path: Path) -> None:
    root = a_tree(
        tmp_path,
        {
            "src/app/domain/enums.py": ENUMS + 'WARM = ("red", "green")\n',
            "migrations/versions/m.py": 'WARM = ("red", "green")\n',
            "tests/unit/test_x.py": 'WARM = ("red", "green")\n',
        },
    )

    assert found(root) == []


def test_a_vocabulary_typed_into_sql_is_a_copy(tmp_path: Path) -> None:
    root = a_tree(
        tmp_path,
        {"src/app/x.py": "Q = \"SELECT 1 FROM t WHERE colour in ('red', 'blue')\"\n"},
    )

    [copy] = check.copies(root)

    assert copy.line == 1 and copy.what.startswith("SQL IN")


def test_sql_in_a_docstring_is_prose(tmp_path: Path) -> None:
    root = a_tree(
        tmp_path,
        {
            "src/app/x.py": (
                '"""Counts rows where colour IN (\'red\', \'blue\')."""\n'
                'def f() -> None:\n    """colour IN (\'red\', \'green\')"""\n'
            )
        },
    )

    assert found(root) == []


def test_a_function_written_twice_is_a_copy(tmp_path: Path) -> None:
    root = a_tree(
        tmp_path,
        {
            "src/app/a.py": f'def first(lookup, key):\n    """One."""{BODY}',
            "src/app/b.py": f'def second(lookup, key):\n    """Another."""{BODY}',
        },
    )

    [copy] = check.copies(root)

    assert (copy.path.as_posix(), copy.line) == ("src/app/b.py", 1)
    assert "first() at src/app/a.py:1" in copy.what


def test_a_short_or_different_body_is_not_a_copy(tmp_path: Path) -> None:
    root = a_tree(
        tmp_path,
        {
            "src/app/a.py": "def first(v):\n    return v + 1\n",
            "src/app/b.py": "def second(v):\n    return v + 1\n",
            "src/app/c.py": f"def third(lookup, key):{BODY}",
            "src/app/d.py": f"def fourth(lookup, key):{BODY.replace('missing', 'absent')}",
        },
    )

    assert found(root) == []


def test_main_fails_on_a_copy_and_passes_without(tmp_path: Path) -> None:
    root = a_tree(tmp_path, {"src/app/x.py": 'WARM = ("red", "green")\n'})

    assert check.main(root) == 1
    assert check.main(a_tree(tmp_path / "clean", {})) == 0
