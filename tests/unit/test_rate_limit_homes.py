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


def test_every_rate_limit_refusal_is_built_by_its_clocks_one_helper() -> None:
    """A function that constructs `RateLimitedError` is a hand-written limit
    unless it is one of the two helpers: found from the code, not a list."""
    builders = {
        (name, node.name)
        for name, tree in _modules()
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and any(
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id == "RateLimitedError"
            for call in ast.walk(node)
        )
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


def test_no_size_figure_is_written_out_by_hand() -> None:
    """A size the API publishes or refuses with is formatted from its constant:
    no string says `5 MB` and no product of `1024 * 1024` stands outside
    `MIB`'s own definition, so a changed limit cannot leave a stale sentence."""
    found = []
    for name, tree in _modules():
        skip = _docstrings(tree)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in skip
                and re.search(r"\d\s*MB\b", node.value)
            ):
                found.append(f"{name}:{node.lineno} {node.value!r}")
            if (
                isinstance(node, ast.BinOp)
                and isinstance(node.op, ast.Mult)
                and "1024 * 1024" in ast.unparse(node)
                and name != "core/config.py"
            ):
                found.append(f"{name}:{node.lineno} {ast.unparse(node)}")

    assert found == []
