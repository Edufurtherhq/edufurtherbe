"""Guards that keep each rate-limit refusal and each upload figure in one place.

Derived from the code: every function in `src/app` that builds a
`RateLimitedError`, every string constant that writes a size in MB, every
`1024 * 1024`. The behaviour of the two refusal helpers is in
`test_rate_limit_refusals.py` and `tests/integration/test_per_user_window.py`.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "app"

#: A megabyte, as `MIB` counts one.
MEBIBYTE = 1 << 20

#: Where a rate-limit refusal may be built: one helper per clock.
REFUSAL_HOMES = {
    ("api/deps/core.py", "within_window"),
    ("infra/db/per_user_cap.py", "refuse_over_window"),
}


def _modules() -> list[tuple[str, ast.Module]]:
    return [
        (path.relative_to(SRC).as_posix(), ast.parse(path.read_text(encoding="utf-8")))
        for path in sorted(SRC.rglob("*.py"))
    ]


def _builds_refusal(node: ast.AST) -> bool:
    """`RateLimitedError(...)` or `errors.RateLimitedError(...)`."""
    if not isinstance(node, ast.Call):
        return False
    called = node.func
    if isinstance(called, ast.Attribute):
        return called.attr == "RateLimitedError"
    return isinstance(called, ast.Name) and called.id == "RateLimitedError"


def test_every_rate_limit_refusal_is_built_by_its_clocks_one_helper() -> None:
    """A function that constructs `RateLimitedError` is a hand-written limit
    unless it is one of the two helpers: found from the code, not a list."""
    builders = {
        (name, node.name)
        for name, tree in _modules()
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and any(_builds_refusal(call) for call in ast.walk(node))
    }

    assert builders == REFUSAL_HOMES


def _docstrings(tree: ast.Module) -> set[int]:
    return {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }


def _is_mebibyte(node: ast.AST) -> bool:
    """A megabyte written out: `1024 * 1024` (in any product), `1024 ** 2`,
    `1 << 20`, or the literal `1048576`."""
    if isinstance(node, ast.Constant):
        return type(node.value) is int and node.value == MEBIBYTE
    if not isinstance(node, ast.BinOp):
        return False
    text = ast.unparse(node)
    return (
        (isinstance(node.op, ast.Mult) and "1024 * 1024" in text)
        or (isinstance(node.op, ast.Pow) and text == "1024 ** 2")
        or (isinstance(node.op, ast.LShift) and text == "1 << 20")
    )


def _mib_definition(name: str, tree: ast.Module) -> set[int]:
    """Every node of `core/config.py`'s `MIB = ...`, the one place a
    megabyte is written out."""
    if name != "core/config.py":
        return set()
    return {
        id(part)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and [ast.unparse(target) for target in node.targets] == ["MIB"]
        for part in ast.walk(node)
    }


def test_no_size_figure_is_written_out_by_hand() -> None:
    """A size the API publishes or refuses with is formatted from its constant:
    no string says `5 MB` and no megabyte is written out (`1024 * 1024`,
    `1024 ** 2`, `1 << 20`, `1048576`) outside `MIB`'s own definition, so a
    changed limit cannot leave a stale sentence."""
    found = []
    for name, tree in _modules():
        skip, exempt = _docstrings(tree), _mib_definition(name, tree)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in skip
                and re.search(r"\d\s*MB\b", node.value)
            ):
                found.append(f"{name}:{node.lineno} {node.value!r}")
            if id(node) not in exempt and _is_mebibyte(node):
                found.append(f"{name}:{node.lineno} {ast.unparse(node)}")

    assert found == []
