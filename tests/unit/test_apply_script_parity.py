"""Every ``--apply`` script runs through `infra.jobs.cli.run_apply_cli`.

Dry run by default, writes only with ``--apply``, on the engine the shared CLI
opens and disposes. Each script's own gaps are patched to "configured" so the
flag is what decides.
"""

from __future__ import annotations

import ast
import sys
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest
from tests.script_fakes import FakeEngine, patch_engine

from app.core.config import Settings
from app.infra.jobs import cli


def _configured(*_args: Any) -> list[str]:
    return []


def _wired(*_args: Any) -> object:
    return object()


def _with_an_origin() -> Settings:
    return Settings(_env_file=None, app_base_url="https://app.test")  # type: ignore[call-arg]


#: (module, what it needs patched to count as configured, its extra arguments).
APPLY_SCRIPTS: list[tuple[str, dict[str, Any], list[str]]] = [
    ("scripts.adopt_default_form", {}, []),
    ("scripts.backfill_degree_levels", {}, []),
    ("scripts.backfill_slugs", {}, []),
    ("scripts.top_up_levels", {}, []),
    ("scripts.queue_bio_drafts", {"missing": _configured}, []),
    (
        "scripts.reschedule_session_reminders",
        {"scheduler_for": _wired, "callback_destination": lambda *_: "https://api.example.test"},
        [],
    ),
    ("scripts.confirm_migrated_sessions", {"missing": _configured}, []),
    (
        "scripts.backfill_emailit_members",
        {"member_audiences": _wired, "audiences_for": _wired},
        [],
    ),
    (
        "scripts.seed_thank_you_invites",
        {
            "get_settings": lambda: _with_an_origin(),
            "audiences_for": _wired,
        },
        ["--audience-id", "aud_x", "--expires", "2027-01-31"],
    ),
]


@pytest.mark.parametrize("apply", [False, True], ids=["dry-run", "apply"])
@pytest.mark.parametrize(("module_name", "configured", "extra"), APPLY_SCRIPTS)
def test_each_apply_script_runs_on_the_shared_cli_s_engine(
    monkeypatch: pytest.MonkeyPatch,
    module_name: str,
    configured: dict[str, Any],
    extra: list[str],
    apply: bool,
) -> None:
    module = import_module(module_name)
    calls: list[dict[str, Any]] = []

    async def recorded(**kwargs: Any) -> int:
        calls.append(kwargs)
        return 0

    engine = FakeEngine()
    monkeypatch.setattr(module, "run", recorded)
    for name, value in configured.items():
        monkeypatch.setattr(module, name, value)
    patch_engine(monkeypatch, engine)
    monkeypatch.setattr(cli, "configure_streams", lambda: None)
    monkeypatch.setattr(sys, "argv", [module_name, *extra, *(["--apply"] if apply else [])])

    assert module.main() == 0
    assert [(call["apply"], call["engine"]) for call in calls] == [(apply, engine)]
    assert engine.disposed


@pytest.mark.parametrize("apply", [False, True], ids=["dry-run", "apply"])
def test_the_posthog_sync_parses_through_the_shared_cli(
    monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    """It keeps its own engine, inside the handler that reports a failure as one line."""
    module = import_module("scripts.sync_posthog_dashboards")
    calls: list[bool] = []
    streams: list[bool] = []
    monkeypatch.setattr(module, "run", lambda flag: calls.append(flag) or 0)
    monkeypatch.setattr(cli, "configure_streams", lambda: streams.append(True))
    monkeypatch.setattr(sys, "argv", ["sync_posthog_dashboards", *(["--apply"] if apply else [])])

    assert module.main() == 0
    assert calls == [apply]
    assert streams == [True]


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


class _ParsedError(Exception):
    """Raised by the stand-in parser so `main` stops once it has parsed."""


@pytest.mark.parametrize(
    ("module_name", "apply_help"),
    [
        ("scripts.reconcile_qstash_schedules", "Apply the printed diff; default is dry-run."),
        ("scripts.reset_app_data", None),
    ],
)
def test_each_hand_run_script_parses_through_the_shared_cli(
    monkeypatch: pytest.MonkeyPatch, module_name: str, apply_help: str | None
) -> None:
    module = import_module(module_name)
    built: list[Any] = []
    parsed: list[Any] = []

    def recorded_parser(description: str | None, *, apply_help: str | None) -> Any:
        built.append((description, apply_help))
        return cli.apply_parser(description, apply_help=apply_help)

    def recorded_parse(parser: Any) -> None:
        parsed.append(parser)
        raise _ParsedError

    monkeypatch.setattr(module, "apply_parser", recorded_parser)
    monkeypatch.setattr(module, "parse_cli", recorded_parse)

    with pytest.raises(_ParsedError):
        module.main()
    assert built == [(module.__doc__, apply_help)]
    assert len(parsed) == 1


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
