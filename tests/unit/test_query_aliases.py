"""Every paged list's `limit` and `cursor` come from `api.deps.pagination`.

Read from the source rather than a hand list: any query parameter written out
inline twice is a copy that can drift (a bound, a description), and one that
spells out a shared alias is the copy the alias replaced.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from pathlib import Path

API = Path(__file__).resolve().parents[2] / "src" / "app" / "api"
ALIASES = API / "deps" / "pagination.py"


def _is_query_annotation(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Subscript)
        and ast.unparse(node.value) == "Annotated"
        and any(isinstance(n, ast.Call) and ast.unparse(n.func) == "Query" for n in ast.walk(node))
    )


def _inline_query_parameters() -> dict[str, list[str]]:
    """Each inline `Annotated[..., Query(...)]` parameter, by its source text."""
    found: dict[str, list[str]] = defaultdict(list)
    for path in sorted(API.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                if arg.annotation is not None and _is_query_annotation(arg.annotation):
                    where = f"{path.relative_to(API).as_posix()}:{arg.lineno} {arg.arg}"
                    found[ast.unparse(arg.annotation)].append(where)
    return found


def _shared_aliases() -> dict[str, str]:
    """The source text of each alias `pagination` declares, to its name."""
    aliases: dict[str, str] = {}
    for node in ast.parse(ALIASES.read_text(encoding="utf-8")).body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and _is_query_annotation(node.value)
        ):
            aliases[ast.unparse(node.value)] = node.targets[0].id
    return aliases


def test_the_shared_module_declares_the_paging_aliases() -> None:
    names = set(_shared_aliases().values())
    assert {"PageLimit", "PageCursor", "NextCursor", "PreviousPageCursor", "QueueLimit"} <= names


def test_no_query_parameter_is_written_out_twice() -> None:
    repeated = {text: where for text, where in _inline_query_parameters().items() if len(where) > 1}
    assert repeated == {}, "declare it once, in api/deps/pagination.py, and use the alias"


def test_no_query_parameter_spells_out_a_shared_alias() -> None:
    aliases = _shared_aliases()
    copies = {
        aliases[text]: where
        for text, where in _inline_query_parameters().items()
        if text in aliases
    }
    assert copies == {}, "use the alias from api/deps/pagination.py"


def test_the_scan_sees_inline_query_parameters() -> None:
    # Endpoint-specific parameters stay inline; a scan that found none would
    # pass the two guards above vacuously.
    assert len(_inline_query_parameters()) > 10
