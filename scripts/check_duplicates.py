"""One rule, one representation (CLAUDE.md non-negotiable 8), where a script can see it.

Three shapes of copy, each one this project has shipped and a human found later:

- **A vocabulary typed out.** Two or more string literals in one tuple, list,
  set or ``Literal[...]``, all of them values of one ``StrEnum`` in
  ``domain/enums.py``. The enum is the vocabulary; a typed copy misses the
  member added next. Use the members, or a set the domain names.
- **A vocabulary typed into SQL.** ``IN ('a', 'b')`` inside a string (a
  ``text()`` query, a ``CheckConstraint``) whose values are one enum's.
  Render it with ``infra.db.types.sql_values`` from the domain's members.
- **A function written twice.** Two functions whose bodies, docstring aside,
  are the same code. Keep one, and call it from both places.

Scope is ``src`` and ``scripts``: ``migrations/`` hold literal snapshots by
design (no migration imports from ``app``), and tests state expected values
on purpose. Docstrings are prose and never scanned.

**What it cannot see**: a copy written differently (a predicate rephrased, a
mapping keyed another way, a rule restated in a docstring), a copy of a
constant that is not an enum, and a function body that differs by a name.
The DRY review before every pull request and the reviewer's Duplication rule
cover those; this covers the shapes a machine can be certain of.

Runs in pre-commit and in CI. Exits non-zero naming every copy. The answer to
a failure is to consolidate, never to add an exception here.
"""

from __future__ import annotations

import ast
import hashlib
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from scripts.check_file_size import docstrings, files

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCOPE = ("src", "scripts")
#: Where the vocabularies live: every ``StrEnum`` the domain defines.
DOMAIN = Path("src/app/domain")
ENUMS = DOMAIN / "enums.py"
#: A function this short repeated is usually a pattern, not a copy.
MIN_STATEMENTS = 4
_SQL_IN = re.compile(r"\bIN\s*\(\s*('[^']*'(?:\s*,\s*'[^']*')+)\s*\)", re.IGNORECASE)
_QUOTED = re.compile(r"'([^']*)'")


@dataclass(frozen=True, slots=True)
class Copy:
    path: Path
    line: int
    what: str


def vocabularies(root: Path) -> dict[str, frozenset[str]]:
    """Each ``StrEnum`` under ``domain/``, read from its source: the member
    values a class assigns as string literals."""
    found: dict[str, frozenset[str]] = {}
    for path in files(root, (DOMAIN.as_posix(),)):
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.ClassDef) and any(
                isinstance(base, ast.Name) and base.id == "StrEnum" for base in node.bases
            ):
                found[node.name] = frozenset(
                    stmt.value.value
                    for stmt in node.body
                    if isinstance(stmt, ast.Assign)
                    and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)
                )
    return found


def _owner(values: set[str], vocab: dict[str, frozenset[str]]) -> str | None:
    if len(values) < 2:
        return None
    owners = sorted(name for name, members in vocab.items() if values <= members)
    return " or ".join(owners) if owners else None


def _body_key(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    prose = {id(doc) for doc in docstrings(node)}
    body = [
        part for part in node.body if not (isinstance(part, ast.Expr) and id(part.value) in prose)
    ]
    statements = sum(1 for part in body for inner in ast.walk(part) if isinstance(inner, ast.stmt))
    if statements < MIN_STATEMENTS:
        return None
    dumped = ast.dump(ast.Module(body=body, type_ignores=[]), include_attributes=False)
    return hashlib.sha256(dumped.encode()).hexdigest()


def copies(root: Path) -> list[Copy]:
    """Every copy under `root`, in path and line order."""
    vocab = vocabularies(root)
    found: list[Copy] = []
    bodies: dict[str, list[tuple[Path, int, str]]] = {}
    for path in files(root, SCOPE):
        rel = path.relative_to(root)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        prose = {id(doc) for doc in docstrings(tree)}
        for node in ast.walk(tree):
            found.extend(_in_node(node, rel, vocab, prose, enums_module=rel == ENUMS))
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                key = _body_key(node)
                if key:
                    bodies.setdefault(key, []).append((rel, node.lineno, node.name))
    for same in bodies.values():
        if len(same) > 1:
            first = same[0]
            found.extend(
                Copy(
                    rel, line, f"{name}() repeats {first[2]}() at {first[0].as_posix()}:{first[1]}"
                )
                for rel, line, name in same[1:]
            )
    return sorted(found, key=lambda copy: (copy.path.as_posix(), copy.line))


def _in_node(
    node: ast.AST,
    rel: Path,
    vocab: dict[str, frozenset[str]],
    prose: set[int],
    *,
    enums_module: bool,
) -> Iterable[Copy]:
    if (
        not enums_module
        and isinstance(node, (ast.Tuple, ast.List, ast.Set))
        and node.elts
        and all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.elts)
    ):
        typed: set[str] = {
            e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)
        }
        owner = _owner(typed, vocab)
        if owner:
            yield Copy(rel, node.lineno, f"{sorted(typed)} typed out; use {owner}")
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in prose:
        for match in _SQL_IN.finditer(node.value):
            values = set(_QUOTED.findall(match.group(1)))
            owner = _owner(values, vocab)
            if owner:
                yield Copy(rel, node.lineno, f"SQL IN {sorted(values)} typed out; render {owner}")


def main(root: Path = PROJECT_ROOT) -> int:
    found = copies(root)
    for copy in found:
        print(f"{copy.path.as_posix()}:{copy.line}: {copy.what}")
    if found:
        print(f"{len(found)} copies: consolidate onto the one representation (non-negotiable 8)")
        return 1
    print("No duplicate vocabularies or functions")
    return 0


if __name__ == "__main__":
    sys.exit(main())
