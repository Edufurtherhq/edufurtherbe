"""DSN resolution and its failure modes.

No database is touched here — this is string handling and error behaviour, which
belongs in the fast tier.
"""

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import QueuePool
from tests.script_fakes import FakeEngine, patch_engine

from app.api.deps import core
from app.core.config import Settings
from app.core.errors import AppError, ConfigurationError
from app.infra.db import engine as engine_module
from app.infra.db.engine import (
    PoolLimits,
    job_pool,
    resolve_async_dsn,
    to_async_dsn,
    web_pool,
)
from app.main import create_app


def settings_with(dsn: str | None) -> Settings:
    """``database_url`` is passed explicitly so an exported DATABASE_URL
    in the developer's shell cannot decide the outcome of these tests."""
    value = SecretStr(dsn) if dsn is not None else None
    return Settings(_env_file=None, environment="ci", database_url=value)


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        (
            "postgresql://u:p@host:5432/db",
            "postgresql+asyncpg://u:p@host:5432/db",
        ),
        # The legacy scheme Heroku popularised and several providers still emit.
        (
            "postgres://u:p@host:5432/db",
            "postgresql+asyncpg://u:p@host:5432/db",
        ),
    ],
)
def test_a_bare_scheme_gains_the_async_driver(given: str, expected: str) -> None:
    """SQLAlchemy picks its driver from the scheme, and a bare one selects the
    synchronous psycopg2 that this project does not install. The resulting import
    error names a package nobody added, a long way from the connection string
    that caused it."""
    assert to_async_dsn(given) == expected


def test_an_explicit_driver_is_left_alone() -> None:
    """An operator who wrote a driver meant it; rewriting would make their
    configuration a lie."""
    dsn = "postgresql+psycopg://u:p@host:5432/db"

    assert to_async_dsn(dsn) == dsn


def test_resolve_applies_the_rewrite() -> None:
    resolved = resolve_async_dsn(settings_with("postgresql://u:p@host:5432/db"))

    assert resolved == "postgresql+asyncpg://u:p@host:5432/db"


def test_a_missing_dsn_raises_configuration_error() -> None:
    with pytest.raises(ConfigurationError) as caught:
        resolve_async_dsn(settings_with(None))

    assert "DATABASE_URL" in str(caught.value)


def test_a_blank_dsn_raises_rather_than_producing_a_broken_url() -> None:
    """An empty string is a configured-but-wrong DSN, which is a different fault
    from an absent one and must not fall through to the rewrite."""
    with pytest.raises(ConfigurationError):
        resolve_async_dsn(settings_with("   "))


def test_configuration_error_is_an_app_error() -> None:
    """So one handler catches it, and so it can never be mapped to a 4xx by
    something that only knows about AppError subclasses."""
    assert issubclass(ConfigurationError, AppError)


@pytest.mark.parametrize("mode", ["disable", "prefer", "require", "verify-ca", "verify-full"])
def test_libpq_sslmode_is_renamed_to_the_asyncpg_spelling(mode: str) -> None:
    """A faithful rename, not a downgrade.

    SQLAlchemy's asyncpg dialect speaks ``ssl`` with the same vocabulary and the
    same meanings — ``ssl=verify-full`` fails on a missing root certificate
    rather than being ignored. Every mode is checked because translating only the
    common ones would silently drop the strict ones, which is the failure that
    would matter.
    """
    resolved = to_async_dsn(f"postgresql://u:p@host:5432/db?sslmode={mode}")

    assert resolved == f"postgresql+asyncpg://u:p@host:5432/db?ssl={mode}"


def test_an_explicit_psycopg_driver_keeps_its_libpq_query() -> None:
    """psycopg speaks libpq natively, so translating there would break a DSN that
    works. The rewrite applies only when the target is asyncpg."""
    dsn = "postgresql+psycopg://u:p@host:5432/db?sslmode=require"

    assert to_async_dsn(dsn) == dsn


def test_pgbouncer_is_rejected_rather_than_dropped() -> None:
    """It signals the transaction pooler, which needs NullPool and a disabled
    statement cache, and which ADR 0005 rejected. Dropping the parameter would
    hide that the DSN names the wrong one."""
    with pytest.raises(ConfigurationError) as caught:
        to_async_dsn("postgresql://u:p@host:5432/db?pgbouncer=true")

    message = str(caught.value)
    assert "pgbouncer" in message
    assert "ADR 0005" in message


def test_a_password_containing_a_percent_survives_the_query_rewrite() -> None:
    """The rewrite parses and rebuilds the URL, so it must not mangle the netloc.

    A literal ``%`` in a password is the character that breaks naive URL
    handling, and it is exactly what a generated Supabase password may contain.
    """
    resolved = to_async_dsn("postgresql://u:pa%%ss%word@host:5432/db?sslmode=require")

    assert resolved == "postgresql+asyncpg://u:pa%%ss%word@host:5432/db?ssl=require"


def test_a_dsn_without_a_query_is_untouched_beyond_the_scheme() -> None:
    assert to_async_dsn("postgresql://u:p@host:5432/db") == "postgresql+asyncpg://u:p@host:5432/db"


def test_the_dsn_is_not_exposed_by_the_settings_repr() -> None:
    """The DSN carries a password and reprs end up in tracebacks."""
    rendered = repr(settings_with("postgresql://u:hunter2@host:5432/db"))

    assert "hunter2" not in rendered


# --------------------------------------------------------------------------
# The statement timeout, and the engine's lifetime
# --------------------------------------------------------------------------

DSN = "postgresql://u:p@host:5432/db"


def recorded_parameters(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    """What `apply_on_connect` was asked to SET; no connection is opened."""
    calls: list[dict[str, str]] = []
    monkeypatch.setattr(
        engine_module, "apply_on_connect", lambda _engine, **parameters: calls.append(parameters)
    )
    return calls


def test_the_engine_sets_the_configured_statement_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = recorded_parameters(monkeypatch)
    configured = settings_with(DSN).model_copy(update={"database_statement_timeout_seconds": 42})

    engine_module.create_database_engine(configured)

    assert calls == [{"statement_timeout": "42s"}]


def test_an_explicit_statement_timeout_overrides_the_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = recorded_parameters(monkeypatch)

    engine_module.create_database_engine(settings_with(DSN), statement_timeout=300)

    assert calls == [{"statement_timeout": "300s"}]


def test_batch_work_runs_without_a_statement_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """A loader or backfill must not be cut off at the request path's limit."""
    calls = recorded_parameters(monkeypatch)

    engine_module.create_database_engine(settings_with(DSN), statement_timeout=None)

    assert calls == []


@pytest.mark.asyncio
async def test_the_engine_is_disposed_even_when_the_work_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = FakeEngine()
    asked: list[dict[str, object]] = []

    def create(_settings: Settings, **options: object) -> FakeEngine:
        asked.append(options)
        return made

    patch_engine(monkeypatch, factory=create)

    with pytest.raises(RuntimeError):
        async with engine_module.database_engine(
            settings_with(DSN), statement_timeout=None
        ) as engine:
            assert engine is made
            raise RuntimeError("the work failed")

    assert made.disposed
    assert asked == [{"statement_timeout": None, "url": None}]


def test_a_negative_statement_timeout_is_refused() -> None:
    with pytest.raises(ValueError, match="negative"):
        engine_module.create_database_engine(settings_with(DSN), statement_timeout=-1)


def test_a_confirmed_url_replaces_database_url() -> None:
    """Reset connects where its operator confirmed, not wherever DATABASE_URL points."""
    built = engine_module.create_database_engine(
        settings_with(None), url="postgresql://u:p@other:5432/elsewhere", statement_timeout=None
    )

    assert built.url.drivername == "postgresql+asyncpg"
    assert built.url.database == "elsewhere"


def limits_of(engine: AsyncEngine) -> tuple[int, int, float]:
    """What a pool was built with: kept open, extra in a burst, seconds waited."""
    pool = engine.pool
    assert isinstance(pool, QueuePool)
    return pool.size(), pool._max_overflow, pool.timeout()


def test_requests_and_jobs_each_get_their_share_from_the_settings() -> None:
    configured = settings_with(DSN).model_copy(
        update={
            "database_pool_size": 3,
            "database_pool_overflow": 6,
            "database_pool_wait_seconds": 7,
            "job_database_pool_size": 1,
            "job_database_pool_overflow": 2,
        }
    )

    web = engine_module.create_database_engine(configured, pool=web_pool(configured))
    jobs = engine_module.create_database_engine(configured, pool=job_pool(configured))

    assert limits_of(web) == (3, 6, 7)
    assert limits_of(jobs) == (1, 2, engine_module.JOB_POOL_WAIT_SECONDS)


def test_the_default_budget_leaves_room_in_the_session_pooler() -> None:
    """Supabase allows 15 clients by default; migrations and scripts need three."""
    defaults = settings_with(DSN)

    both = [web_pool(defaults), job_pool(defaults)]

    assert sum(share.size + share.overflow for share in both) == 12


def test_a_script_keeps_the_library_defaults() -> None:
    assert limits_of(engine_module.create_database_engine(settings_with(DSN))) == (5, 10, 30)


@pytest_asyncio.fixture
async def no_engine_kept() -> AsyncIterator[None]:
    """The process's engines, closed before and after: they are cached for its life."""
    await core.close_engines()
    yield
    await core.close_engines()


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_engine_kept")
async def test_shutdown_closes_only_the_engines_that_were_opened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made: list[FakeEngine] = []
    shares: list[object] = []

    def create(_settings: Settings, *, pool: PoolLimits) -> FakeEngine:
        made.append(FakeEngine())
        shares.append(pool)
        return made[-1]

    monkeypatch.setattr(core, "create_database_engine", create)
    monkeypatch.setattr(core, "get_settings", lambda: settings_with(DSN))
    app = create_app(settings_with(DSN))
    async with app.router.lifespan_context(app):
        pass
    assert made == []

    async with app.router.lifespan_context(app):
        assert core.get_job_engine() is core.get_job_engine()
        core.get_session_factory()

    assert shares == [job_pool(settings_with(DSN)), web_pool(settings_with(DSN))]
    assert [engine.disposed for engine in made] == [True, True]
    # A later caller gets a new engine, never the closed one.
    assert core.get_job_engine() is not made[0]
