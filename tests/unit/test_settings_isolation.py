"""Every `Settings` a test builds ignores the developer's dotenv file.

`Settings()` reads `ENV_FILE`, so a test that builds one without
`_env_file=None` passes or fails by what one machine's `.env` holds. Read from
the files, so a new offender is caught without anyone listing it.
"""

from __future__ import annotations

import ast
from pathlib import Path

TESTS = Path(__file__).resolve().parents[1]


def settings_reading_dotenv(source: str) -> list[int]:
    """The line of every `Settings(...)` naming no `_env_file`. One that unpacks
    `**kwargs` is not judged: the name may be inside. Nor is a file that
    defines a `Settings` stand-in of its own, which reads nothing."""
    nodes = list(ast.walk(ast.parse(source)))
    if any(isinstance(node, ast.ClassDef) and node.name == "Settings" for node in nodes):
        return []
    return [
        node.lineno
        for node in nodes
        if isinstance(node, ast.Call)
        and "Settings" in (getattr(node.func, "id", None), getattr(node.func, "attr", None))
        and not any(keyword.arg in ("_env_file", None) for keyword in node.keywords)
    ]


def test_the_check_sees_a_bare_call_and_passes_an_isolated_one() -> None:
    assert settings_reading_dotenv("Settings()\nconfig.Settings(debug=True)") == [1, 2]
    assert settings_reading_dotenv("Settings(_env_file=None, debug=True)") == []
    assert settings_reading_dotenv("class Settings: ...\nSettings()") == []


def test_no_test_builds_settings_from_the_dotenv_file() -> None:
    offenders = [
        f"{path.relative_to(TESTS).as_posix()}:{line}"
        for path in sorted(TESTS.rglob("*.py"))
        for line in settings_reading_dotenv(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []
