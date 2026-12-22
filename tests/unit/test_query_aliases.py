"""Every paged list's `limit` and `cursor` come from `api.deps.pagination`.

Read from the source rather than a hand list: any query parameter written out
inline twice is a copy that can drift (a bound, a description), and one that
spells out a shared alias, in its text or in the bounds FastAPI evaluates
(`le=200` for `le=QUEUE_PAGE_SIZE`), is the copy the alias replaced.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import typing
from collections import defaultdict
from pathlib import Path
from typing import Any

from fastapi.params import Query as QueryInfo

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


#: What makes two query parameters the same parameter: its type, bounds,
#: wording and default, as FastAPI publishes them.
Bounds = tuple[str, Any, Any, str | None, Any]


def _bounds(hint: Any, default: Any) -> Bounds:
    base, *extras = typing.get_args(hint)
    info = next(extra for extra in extras if isinstance(extra, QueryInfo))
    ge = next((m.ge for m in info.metadata if hasattr(m, "ge")), None)
    le = next((m.le for m in info.metadata if hasattr(m, "le")), None)
    return (repr(base), ge, le, info.description, default)


def _evaluated_inline_parameters() -> tuple[dict[Bounds, list[str]], list[str]]:
    """Each inline query parameter by its evaluated `Bounds`, and any the
    scan found in source but could not evaluate."""
    found: dict[Bounds, list[str]] = defaultdict(list)
    unresolved: list[str] = []
    for path in sorted(API.rglob("*.py")):
        relative = path.relative_to(API).with_suffix("")
        module = importlib.import_module(".".join(("app", "api", *relative.parts)))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                if arg.annotation is None or not _is_query_annotation(arg.annotation):
                    continue
                where = f"{relative.as_posix()}.py:{arg.lineno} {arg.arg}"
                function = getattr(module, node.name, None)
                if function is None:
                    unresolved.append(where)
                    continue
                hint = typing.get_type_hints(function, include_extras=True)[arg.arg]
                default = inspect.signature(function).parameters[arg.arg].default
                found[_bounds(hint, default)].append(where)
    return found, unresolved


def _evaluated_aliases() -> dict[Bounds, str]:
    """Each shared alias's `Bounds`, used as every alias is: `= None`."""
    module = importlib.import_module("app.api.deps.pagination")
    return {_bounds(getattr(module, name), None): name for name in _shared_aliases().values()}


def test_the_shared_module_declares_the_paging_aliases() -> None:
    names = set(_shared_aliases().values())
    assert {"PageLimit", "PageCursor", "NextCursor", "PreviousPageCursor", "QueueLimit"} <= names


def test_no_query_parameter_is_written_out_twice() -> None:
    repeated = {text: where for text, where in _inline_query_parameters().items() if len(where) > 1}
    assert repeated == {}, "declare it once and share it, from api/deps/pagination.py"


def test_no_query_parameter_spells_out_a_shared_alias() -> None:
    aliases = _shared_aliases()
    copies = {
        aliases[text]: where
        for text, where in _inline_query_parameters().items()
        if text in aliases
    }
    assert copies == {}, "declare it once and share it: use the alias from api/deps/pagination.py"


def test_no_query_parameter_repeats_a_shared_alias_s_bounds() -> None:
    # The text can differ and the parameter be the same: `le=200` for
    # `le=QUEUE_PAGE_SIZE`. Compared as FastAPI evaluates them.
    aliases = _evaluated_aliases()
    found, unresolved = _evaluated_inline_parameters()
    assert unresolved == []
    copies = {aliases[bounds]: where for bounds, where in found.items() if bounds in aliases}
    assert copies == {}, "declare it once and share it: use the alias from api/deps/pagination.py"


def test_no_query_parameter_is_evaluated_twice() -> None:
    found, _ = _evaluated_inline_parameters()
    repeated = {bounds: where for bounds, where in found.items() if len(where) > 1}
    assert repeated == {}, "declare it once and share it, from api/deps/pagination.py"


def test_the_evaluation_sees_every_alias_and_inline_parameter() -> None:
    assert len(_evaluated_aliases()) == len(_shared_aliases())
    found, _ = _evaluated_inline_parameters()
    assert sum(map(len, found.values())) == sum(map(len, _inline_query_parameters().values()))


def test_the_scan_sees_inline_query_parameters() -> None:
    # Endpoint-specific parameters stay inline; a scan that found none would
    # pass the two guards above vacuously.
    assert len(_inline_query_parameters()) > 10
