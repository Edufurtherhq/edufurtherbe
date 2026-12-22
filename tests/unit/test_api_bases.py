"""A field group a shared base declares is declared there alone, and the
private no-store header is set by its one helper.

Read from the source: a model that writes out every field of a base again is
the copy the base replaced, whatever it is named.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from pydantic import BaseModel

from app.api.deps.core import PRIVATE_NO_STORE
from app.api.schemas.common import PersonCardRead
from app.api.schemas.reviews import ReviewBaseRead

API = Path(__file__).resolve().parents[2] / "src" / "app" / "api"
SCHEMAS = API / "schemas"


def _annotated_fields() -> dict[str, set[str]]:
    """Each schema class's own annotated field names, keyed `file:Class`."""
    found: dict[str, set[str]] = {}
    for path in sorted(SCHEMAS.glob("*.py")):
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.ClassDef):
                found[f"{path.name}:{node.name}"] = {
                    stmt.target.id
                    for stmt in node.body
                    if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)
                }
    return found


@pytest.mark.parametrize("base", [PersonCardRead, ReviewBaseRead])
def test_no_model_writes_out_a_shared_base_again(base: type[BaseModel]) -> None:
    group = set(base.model_fields)
    copies = [
        where
        for where, fields in _annotated_fields().items()
        if group <= fields and not where.endswith(f":{base.__name__}")
    ]
    assert copies == [], f"extend {base.__name__} instead"


@pytest.mark.parametrize("base", [PersonCardRead, ReviewBaseRead])
def test_the_scan_sees_the_base(base: type[BaseModel]) -> None:
    assert any(where.endswith(f":{base.__name__}") for where in _annotated_fields())


def _sets_cache_control(target: ast.expr) -> bool:
    return (
        isinstance(target, ast.Subscript)
        and isinstance(target.value, ast.Attribute)
        and target.value.attr == "headers"
        and isinstance(target.slice, ast.Constant)
        and target.slice.value == "Cache-Control"
    )


def test_private_no_store_is_set_by_its_helper_alone() -> None:
    setters = [
        f"{path.relative_to(API).as_posix()}:{node.lineno}"
        for path in sorted(API.rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Assign)
        and any(_sets_cache_control(t) for t in node.targets)
        and ast.unparse(node.value) == "PRIVATE_NO_STORE"
    ]
    assert any(s.startswith("deps/core.py:") for s in setters), "the helper is gone"
    assert [s for s in setters if not s.startswith("deps/core.py:")] == [], (
        "call private_no_store(response)"
    )


def _docstrings(tree: ast.Module) -> set[int]:
    """The ids of every docstring node: prose, never a value."""
    owners = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
    ]
    return {
        id(owner.body[0].value)
        for owner in owners
        if owner.body
        and isinstance(owner.body[0], ast.Expr)
        and isinstance(owner.body[0].value, ast.Constant)
    }


def test_the_private_no_store_value_is_written_once() -> None:
    # An exact string, so a description that quotes the header
    # ("`Cache-Control: private, no-store`.") is not a copy; the dict form in
    # deps/files.py names PRIVATE_NO_STORE and is not one either.
    copies = []
    for path in sorted(API.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        prose = _docstrings(tree)
        copies += [
            f"{path.relative_to(API).as_posix()}:{node.lineno}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and node.value == PRIVATE_NO_STORE
            and id(node) not in prose
        ]
    assert len([c for c in copies if c.startswith("deps/core.py:")]) == 1, copies
    assert [c for c in copies if not c.startswith("deps/core.py:")] == [], (
        "use PRIVATE_NO_STORE or private_no_store(response)"
    )
