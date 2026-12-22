"""No test module imports another test module (DRY audit, PR 13).

A helper two suites share lives in a helpers module (`tests/*/helpers/`,
`factories.py`, `conftest.py`), never in a `test_*.py` file. Importing a test
module couples its tests to another suite's helpers, and a renamed or deleted
test file breaks suites that never ran it. Read from the files, so a new
offender is caught without anyone listing it.
"""

from __future__ import annotations

import ast
from pathlib import Path

TESTS = Path(__file__).resolve().parents[1]


def _is_test_module(dotted: str) -> bool:
    return dotted.rsplit(".", 1)[-1].startswith("test_")


def imports_of_test_modules(source: str) -> list[str]:
    """Every module a test file imports whose own name is `test_*`: by statement,
    by `import_module`/`__import__` with a literal name, or in `pytest_plugins`.
    A name built at run time, or a file loaded by path, is not seen."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            package = node.module or ""
            if _is_test_module(package):
                found.append(package)
            else:
                found.extend(
                    f"{package}.{alias.name}" for alias in node.names if _is_test_module(alias.name)
                )
        elif isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names if _is_test_module(alias.name))
        elif _loads_modules_by_name(node):
            found.extend(
                leaf.value
                for leaf in ast.walk(node)
                if isinstance(leaf, ast.Constant)
                and isinstance(leaf.value, str)
                and _is_test_module(leaf.value)
            )
    return found


def _loads_modules_by_name(node: ast.AST) -> bool:
    if isinstance(node, ast.Call):
        called = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
        return called in {"import_module", "__import__"}
    return isinstance(node, ast.Assign) and any(
        isinstance(target, ast.Name) and target.id == "pytest_plugins" for target in node.targets
    )


def test_the_check_sees_every_import_form() -> None:
    assert imports_of_test_modules("from tests.integration.test_x import a") == [
        "tests.integration.test_x"
    ]
    assert imports_of_test_modules("import tests.unit.test_y") == ["tests.unit.test_y"]
    assert imports_of_test_modules("from tests.integration import test_z") == [
        "tests.integration.test_z"
    ]
    for by_name in (
        'importlib.import_module("tests.unit.test_y")',
        'import_module("tests.unit.test_y")',
        'pytest_plugins = ["tests.unit.test_y"]',
    ):
        assert imports_of_test_modules(by_name) == ["tests.unit.test_y"], by_name
    assert imports_of_test_modules("from tests.integration.helpers.x import a") == []
    assert imports_of_test_modules('import_module("app.main")') == []


def test_no_test_module_imports_another() -> None:
    offenders = {
        path.relative_to(TESTS).as_posix(): found
        for path in sorted(TESTS.rglob("*.py"))
        if (found := imports_of_test_modules(path.read_text(encoding="utf-8")))
    }
    assert len(list(TESTS.rglob("test_*.py"))) > 100, "the scan found no test files"
    assert offenders == {}
