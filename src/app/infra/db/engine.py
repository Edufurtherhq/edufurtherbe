"""Engine and session construction.

The only place the database URL is read. Nothing else calls
``settings.database_url.get_secret_value()``.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Final, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import event
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import Pool

from app.core.config import Settings
from app.core.errors import ConfigurationError

ASYNC_DRIVER = "postgresql+asyncpg"

#: What a query raises when its pool is full and nothing came free in time. Named
#: here so the wiring layer can answer it without naming the driver.
NoConnectionFree = PoolTimeoutError

#: Seconds asyncpg waits to open a connection. Its default is 60, which turns an
#: unreachable database into a minute-long hang per request.
CONNECT_TIMEOUT = 10

# Supabase, Heroku and most managed providers hand out a bare ``postgresql://``
# (and sometimes the legacy ``postgres://``). SQLAlchemy reads the scheme to pick
# a driver, so a bare scheme selects the *synchronous* psycopg2 driver, which is
# not installed — the failure is an obscure import error a long way from the
# connection string that caused it.
_BARE_SCHEMES = ("postgresql://", "postgres://")


# libpq query parameters that asyncpg does not accept. Without handling, each
# surfaces as `TypeError: connect() got an unexpected keyword argument 'sslmode'`
# from inside the driver — an error naming neither the connection string nor the
# driver choice that caused it.
#
# `sslmode` is a faithful rename. SQLAlchemy's asyncpg dialect speaks `ssl` with
# the same vocabulary and the same meanings — verified: `ssl=verify-full` fails on
# a missing root certificate rather than being ignored, so translating does not
# quietly weaken TLS.
_LIBPQ_RENAMES = {"sslmode": "ssl"}

# Rejected rather than dropped. `pgbouncer=true` says the DSN points at
# Supabase's transaction pooler, which needs `NullPool` and a disabled asyncpg
# statement cache. ADR 0005 settled on the session pooler, so discarding the
# parameter would hide that the DSN names the other one.
_LIBPQ_REJECTED = {
    "pgbouncer": (
        "indicates Supabase's transaction pooler, which needs NullPool and a "
        "disabled statement cache. This service uses the session pooler "
        "(ADR 0005): copy that connection string, on port 5432, instead."
    ),
}

# THIS IS A DENYLIST, AND THAT IS ITS LIMIT. It covers the two parameters
# Supabase actually emits. Other libpq-only spellings — sslcert, sslrootcert,
# target_session_attrs — still reach asyncpg and still raise TypeError. Add them
# here when one is met rather than pre-empting the whole of libpq.


def _normalise_query(dsn: str) -> str:
    """Translate or reject libpq query parameters asyncpg cannot accept."""
    parts = urlsplit(dsn)
    if not parts.query:
        return dsn

    translated = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key in _LIBPQ_REJECTED:
            raise ConfigurationError(
                f"DATABASE_URL carries '{key}', which the asyncpg "
                f"driver cannot accept. It {_LIBPQ_REJECTED[key]}"
            )
        translated.append((_LIBPQ_RENAMES.get(key, key), value))

    return urlunsplit(parts._replace(query=urlencode(translated)))


def to_async_dsn(dsn: str) -> str:
    """Rewrite a bare PostgreSQL scheme to the async driver, and fix its query.

    An explicit driver (anything with a ``+`` in the scheme) is left alone: an
    operator who wrote ``postgresql+psycopg://`` meant it, and silently rewriting
    it would make their configuration a lie. Its query string is left alone too —
    psycopg speaks libpq natively, so translating ``sslmode`` there would break a
    DSN that works.
    """
    for scheme in _BARE_SCHEMES:
        if dsn.startswith(scheme):
            dsn = f"{ASYNC_DRIVER}://{dsn[len(scheme) :]}"
            break

    if ASYNC_DRIVER in dsn.split("://", 1)[0]:
        return _normalise_query(dsn)
    return dsn


def resolve_async_dsn(settings: Settings) -> str:
    """Return the configured DSN with an async driver, or raise if absent."""
    if settings.database_url is None:
        raise ConfigurationError(
            "DATABASE_URL is not set. The application needs a "
            "PostgreSQL connection string; see .env.example."
        )

    dsn = settings.database_url.get_secret_value().strip()
    if not dsn:
        raise ConfigurationError("DATABASE_URL is set but empty.")

    return to_async_dsn(dsn)


#: `create_database_engine`'s default: the statement timeout comes from
#: ``DATABASE_STATEMENT_TIMEOUT_SECONDS``.
FROM_SETTINGS: Final = "settings"

#: Seconds, the setting's, or ``None`` for no ``SET statement_timeout`` at all.
StatementTimeout = int | None | Literal["settings"]


#: How long a scheduled job waits for one of the jobs' connections. Longer than a
#: request's wait: nobody is watching, and QStash retries a job that gives up.
JOB_POOL_WAIT_SECONDS = 30


@dataclass(frozen=True, slots=True)
class PoolLimits:
    """One engine's share of the connection budget (ADR 0005)."""

    size: int
    overflow: int
    wait_seconds: int
    #: Seconds Postgres lets a transaction sit idle before it ends it; ``None``,
    #: for as long as it likes.
    idle_transaction_seconds: int | None = None


#: Nothing a request does leaves its transaction idle (decision 402), so this is
#: for the bug that does: it frees the locks and the connection, and the request
#: fails. The jobs have none, since a run may pause between two vendor calls.
REQUEST_IDLE_TRANSACTION_SECONDS = 60


def web_pool(settings: Settings) -> PoolLimits:
    """The share of requests."""
    return PoolLimits(
        settings.database_pool_size,
        settings.database_pool_overflow,
        settings.database_pool_wait_seconds,
        REQUEST_IDLE_TRANSACTION_SECONDS,
    )


def job_pool(settings: Settings) -> PoolLimits:
    """The share of the scheduled jobs, however many run at once."""
    return PoolLimits(
        settings.job_database_pool_size, settings.job_database_pool_overflow, JOB_POOL_WAIT_SECONDS
    )


def create_database_engine(
    settings: Settings,
    *,
    pool: PoolLimits | None = None,
    poolclass: type[Pool] | None = None,
    async_creator: Callable[[], Awaitable[Any]] | None = None,
    statement_timeout: StatementTimeout = FROM_SETTINGS,
    url: str | None = None,
) -> AsyncEngine:
    """Build the engine.

    ``url`` replaces ``DATABASE_URL``, for a command whose operator named and
    confirmed the target database (`infra/etl/reset.py`).

    ``statement_timeout`` is the setting's unless given: the request path and
    the scheduled jobs keep it. ``None`` sets none, for batch work (a loader,
    a backfill) that must not be cut off at the request path's limit.

    ``pool`` is this engine's share of the connection budget. The service's two
    engines pass theirs; a script, which uses one or two connections and ends,
    keeps SQLAlchemy's defaults.

    ``poolclass`` and ``async_creator`` are for the test suite's rolled-back
    engine (one connection it opens itself, with its own connect timeout);
    left unset they are SQLAlchemy's defaults, and everything else is the same.

    ``pool_pre_ping`` because managed Postgres closes idle connections without
    telling the client, and the first query on a dead connection fails rather
    than reconnecting. One extra round trip per checkout buys that away.

    ``echo`` stays off deliberately: SQLAlchemy's echo writes full statements
    including bound parameters, which for this schema means user emails and
    profile text in the application log.

    **The pooler is Supabase's session mode** (ADR 0005). Its transaction mode is
    incompatible with client-side prepared statements, and using it would mean
    ``poolclass=NullPool`` plus a disabled asyncpg statement cache.
    """
    if isinstance(statement_timeout, int) and statement_timeout < 0:
        raise ValueError(f"statement_timeout must not be negative: {statement_timeout}")
    limits = (
        {}
        if pool is None
        else {
            "pool_size": pool.size,
            "max_overflow": pool.overflow,
            "pool_timeout": pool.wait_seconds,
        }
    )
    engine = create_async_engine(
        to_async_dsn(url) if url is not None else resolve_async_dsn(settings),
        pool_pre_ping=True,
        echo=False,
        connect_args={"timeout": CONNECT_TIMEOUT},
        poolclass=poolclass,
        async_creator=async_creator,
        **limits,
    )
    seconds = (
        settings.database_statement_timeout_seconds
        if statement_timeout == FROM_SETTINGS
        else statement_timeout
    )
    if seconds is not None:
        apply_on_connect(engine, statement_timeout=f"{seconds}s")
    if pool is not None and pool.idle_transaction_seconds is not None:
        apply_on_connect(
            engine, idle_in_transaction_session_timeout=f"{pool.idle_transaction_seconds}s"
        )
    return engine


@asynccontextmanager
async def database_engine(
    settings: Settings,
    *,
    statement_timeout: StatementTimeout = FROM_SETTINGS,
    url: str | None = None,
) -> AsyncIterator[AsyncEngine]:
    """An engine for one unit of work (a job, a script), disposed however it ends."""
    engine = create_database_engine(settings, statement_timeout=statement_timeout, url=url)
    try:
        yield engine
    finally:
        await engine.dispose()


def apply_on_connect(engine: AsyncEngine, **parameters: str) -> None:
    """Set Postgres session parameters on every new connection.

    **A plain ``SET`` once connected, not a startup parameter**: a pooler in
    front of Postgres may refuse startup parameters it does not know.
    Session-level, so it holds for the connection's whole life in the pool,
    across transactions — on a direct connection or a session-mode pooler. A
    transaction-mode pooler would scatter it across backends; that mode is
    unsupported (ADR 0005; it also breaks prepared statements). Raw
    asyncpg, so the SQLAlchemy adapter opens no transaction around it.
    """
    statements = [f"SET {name} = '{value}'" for name, value in parameters.items()]

    @event.listens_for(engine.sync_engine, "connect")
    def _apply(dbapi_connection: Any, _record: Any) -> None:
        for statement in statements:
            dbapi_connection.run_async(lambda conn, sql=statement: conn.execute(sql))


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Build the session factory.

    ``expire_on_commit=False`` because the default expires every attribute at
    commit, so the next attribute access re-queries — from synchronous context
    during serialization, which under asyncio raises ``MissingGreenlet`` and
    blames the schema rather than the commit that caused it.
    """
    return async_sessionmaker(engine, expire_on_commit=False)
