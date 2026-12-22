"""No script or `src/` module builds a raw engine, and batch work opens the shared
one without the request path's statement timeout.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
#: The one module that may call `create_async_engine`: the shared factory.
ENGINE_MODULE = ROOT / "src" / "app" / "infra" / "db" / "engine.py"


def test_nothing_builds_a_raw_engine() -> None:
    """`create_database_engine` carries `pool_pre_ping` and the timeouts; a raw
    `create_async_engine` in a script or in `src/` skips them."""
    sources = [*SCRIPTS.rglob("*.py"), *(ROOT / "src").rglob("*.py")]
    raw = [
        str(path.relative_to(ROOT))
        for path in sources
        if path != ENGINE_MODULE and "create_async_engine" in path.read_text(encoding="utf-8")
    ]

    assert raw == []


#: Batch work that must not be cut off at the request path's statement timeout.
BATCH_SCRIPTS = [
    "load_availability",
    "load_credits",
    "load_identity",
    "load_messages",
    "load_profiles",
    "load_reviews",
    "load_sessions",
    "derive_common_languages",
    "dev_token",
    "migrate_assets",
    "provision_auth",
]

ENGINE_FACTORIES = {"create_database_engine", "database_engine"}


#: The scripts above, and the app reset, which runs its own SET LOCAL timeouts.
BATCH_SOURCES = [SCRIPTS / f"{name}.py" for name in BATCH_SCRIPTS] + [
    ROOT / "src" / "app" / "infra" / "etl" / "reset.py"
]


@pytest.mark.parametrize("source", BATCH_SOURCES, ids=lambda path: path.stem)
def test_a_batch_script_opens_its_engine_without_a_statement_timeout(source: Path) -> None:
    name = source.stem
    tree = ast.parse(source.read_text(encoding="utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in ENGINE_FACTORIES
    ]

    assert calls, f"{name} opens no engine"
    for call in calls:
        timeout = next((k.value for k in call.keywords if k.arg == "statement_timeout"), None)
        assert isinstance(timeout, ast.Constant) and timeout.value is None, (
            f"{name}:{call.lineno} must pass statement_timeout=None"
        )
