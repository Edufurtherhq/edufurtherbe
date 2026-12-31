"""Fixtures shared across every tier."""

import asyncio
import copy
import importlib.util
import io
import json
import os
import socket
import threading
import uuid
import zipfile
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum, auto
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar, Final, Literal

import httpx
import pytest
import pytest_asyncio
import sentry_sdk
import structlog
import uvicorn
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import SecretStr
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from starlette.types import ASGIApp
from tests.savepoint import rolled_back_engine, run_sql

from app.api.limits import BodyLimitMiddleware
from app.core.config import Settings, get_settings
from app.domain.availability import booking_window
from app.domain.credits import CreditLadder, credit_ladder
from app.domain.handles import random_token
from app.domain.sessions import response_window
from app.domain.slugs import placeholder_slug
from app.domain.transform.identity import ROLE_FIELD
from app.infra.auth.admin import SupabaseAdminClient
from app.infra.auth.dev_tokens import mint_dev_token
from app.infra.auth.supabase import SupabaseTokenVerifier
from app.infra.db.engine import create_database_engine, create_session_factory
from app.infra.db.provisioning_store import ProvisioningStore
from app.infra.storage.supabase import SupabaseStorage
from app.main import create_app

# Before any helper is imported: pytest shows a failed assert's values only in
# the modules it rewrites, which are test modules and conftest unless named here.
pytest.register_assert_rewrite("tests.integration.helpers", "tests.unit.helpers")

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# Test-harness variables, not application configuration — which is why they are
# read here with `os.environ` rather than added to `Settings`. The
# no-inline-os.environ house rule governs application config.
#
# `TEST_` keeps them clear of the real settings: `DATABASE_URL` is now a live
# unprefixed field, so a bare name here would collide with the thing under test.
DB_URL_ENV = "TEST_DATABASE_URL"
REQUIRE_DB_ENV = "REQUIRE_DB_TESTS"

_SKIP_REASON = (
    f"No database. Start one with `docker compose up -d` and set "
    f"{DB_URL_ENV}=postgresql://edufurther:edufurther@localhost:55432/edufurther"
)


#: The booking window an unconfigured deployment runs with — read from the
#: settings defaults, never retyped, so a test calling a store directly uses
#: exactly what the app would (Round 5).
PLATFORM_WINDOW = booking_window(Settings(_env_file=None))

#: The response window an unconfigured deployment runs with (decision 278), read
#: the same way.
PLATFORM_RESPONSE_WINDOW = response_window(Settings(_env_file=None))


@pytest.fixture
def settings() -> Settings:
    """Explicit settings, so a test never depends on the developer's environment.

    ``_env_file=None`` is load-bearing. Without it the fixture still reads
    whatever ``.env`` happens to sit in the working directory, and any field not
    pinned below silently takes that file's value — init arguments outrank a
    dotenv value, so the fields named here hid the leak rather than preventing it.
    """
    return Settings(_env_file=None, environment="ci", debug=False)


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings)) as test_client:
        yield test_client


@pytest.fixture(scope="session")
def _published_spec() -> dict[str, Any]:
    return create_app(Settings(_env_file=None)).openapi()


@pytest.fixture
def openapi_spec(_published_spec: dict[str, Any]) -> dict[str, Any]:
    """The published spec of an unconfigured app, built once per worker.

    Building it is about two seconds (every route's models, walked), and some
    thirty files read it, several in parametrised tests that each rebuilt it.
    Each test gets a copy, so one that changes it cannot reach the next.
    ``test_export_openapi`` and the tests that configure the app differently
    build their own, on purpose.
    """
    return copy.deepcopy(_published_spec)


# --------------------------------------------------------------------------
# The ASGI client every API test shares
#
# These began in `test_api_me.py`. A second API test file needed the same
# fixture, the same signing key and the same seeded user, and copying them is
# the case non-negotiable #8 names: a test double that exists in two places is a
# defect, because the copies drift and the drifted one still passes.
# --------------------------------------------------------------------------

#: Local signing key, used only to mint tokens for tests. Flagged by S105 as a
#: hardcoded credential, which is exactly what it is — a test that verified
#: signatures against a real key would be testing the key, not the verifier.
SECRET = "test-signing-secret-for-local-tests"  # noqa: S105
PROBLEM_JSON = "application/problem+json"


def api_token(
    subject: str | uuid.UUID,
    *,
    secret: str = SECRET,
    email: str | None = None,
    **overrides: Any,
) -> str:
    """A token for ``subject``, signed with the local test key.

    The claim set lives in ``app.infra.auth.dev_tokens`` rather than here,
    because ``scripts/dev_token.py`` mints the same shape for a developer calling
    the API by hand. Two copies would be non-negotiable #8 in exactly the form
    this file warns about above — and the copy that drifts is the one that keeps
    passing, because it is the one the suite exercises.

    **No email unless one is asked for.** A token with an email creates its
    account on first sign-in (#178), so a default address would quietly give
    every stranger in the suite an account — and a test meaning "a caller we do
    not know" would pass for some other reason. Pass `email=` to mean a sign-in.
    """
    return mint_dev_token(subject, secret=secret, email=email, **overrides)


def bearer(value: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {value}"}


#: A body every party may send to decline, withdraw or cancel: a reason code is
#: required (owner, 2026-10-10), and `other` is the one both sides may give. For
#: tests whose subject is not the reason.
A_REASON: dict[str, str] = {"reason_code": "other"}


@pytest.fixture
def api_storage() -> SupabaseStorage | None:
    """No bucket by default; overridden by the tests that upload.

    A default of `None` rather than a working fake keeps `app.state.storage`
    unset everywhere else — so a route that reaches storage without meaning to
    fails loudly instead of quietly writing into a test double.
    """
    return None


def build_api_app(
    db_engine: AsyncEngine, api_storage: SupabaseStorage | None, settings: Settings
) -> Any:
    """An app bound to this test's database, with the settings it should run on.

    **Extracted so a test wanting different configuration does not rebuild the
    wiring.** `_configured` resolves through `app.state.settings`, so changing an
    environment variable no longer reaches a running app — which is the seam
    working, and which means the only way to exercise a different credit ladder
    end to end is to build the app with different settings.
    """
    app = create_app(settings)
    app.state.session_factory = create_session_factory(db_engine)
    app.state.token_verifier = SupabaseTokenVerifier(secret=SECRET)
    if api_storage is not None:
        app.state.storage = api_storage
    return app


def settings_on(database: str) -> Settings:
    """The default settings on ``database``, reading nothing from this machine."""
    return Settings(_env_file=None, database_url=SecretStr(database))


def client_for(app: Any) -> httpx.AsyncClient:
    """An ASGI client for `app` — the one way a test talks to an app it built.

    Used as `async with client_for(app) as client:` by `api_client` and by every
    test that builds its own app to change what it is configured with.
    """
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest_asyncio.fixture
async def api_client(
    db_engine: AsyncEngine, api_storage: SupabaseStorage | None
) -> AsyncIterator[httpx.AsyncClient]:
    """An app bound to this test's disposable database and a local signing key.

    Both are injected through ``app.state`` rather than the process-wide caches,
    so nothing here mutates state another test would inherit.

    ``httpx.AsyncClient`` over ASGI rather than ``TestClient``: the sync client
    drives the app on its own event loop, while ``db_engine`` is bound to the one
    pytest-asyncio is running. asyncpg notices, and the failure reads "attached
    to a different loop" — which sounds like an asyncpg bug and is a test-harness
    one.
    """
    app = build_api_app(db_engine, api_storage, Settings(_env_file=None))
    async with client_for(app) as async_client:
        yield async_client


def _sync_dsn(url: str) -> str:
    """Strip any SQLAlchemy driver suffix — asyncpg.connect wants a bare DSN."""
    return url.replace("postgresql+asyncpg://", "postgresql://", 1)


@pytest.fixture(scope="session")
def admin_database_url() -> str:
    """The maintenance connection, or skip.

    ``REQUIRE_DB_TESTS=1`` turns the skip into a failure. CI sets it, so a
    misconfigured runner cannot quietly report green with the entire database
    tier absent — a skipped test and a passing test are indistinguishable in a
    summary line, and this repository has been bitten by that shape before.
    """
    url = os.environ.get(DB_URL_ENV)
    if url:
        return _sync_dsn(url)
    if os.environ.get(REQUIRE_DB_ENV) == "1":
        pytest.fail(f"{REQUIRE_DB_ENV}=1 but {DB_URL_ENV} is unset. {_SKIP_REASON}")
    pytest.skip(_SKIP_REASON)


async def _create_database(admin_url: str, name: str, template: str | None = None) -> None:
    """``CREATE DATABASE``, empty or copied from ``template``.

    It cannot run inside a transaction or take bind parameters, hence the raw
    connection and the interpolated names. Every name is built in this file from
    a uuid4 hex string, so none is caller-controlled.
    """
    source = f' TEMPLATE "{template}"' if template else ""
    await run_sql(admin_url, f'CREATE DATABASE "{name}"{source}')


async def _drop_database(admin_url: str, name: str) -> None:
    # FORCE ends any backend still on it in the same statement; a separate
    # terminate first left a window in which the drop saw one not yet gone.
    await run_sql(admin_url, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@contextmanager
def _scratch_database(admin_url: str, prefix: str, template: str | None = None) -> Iterator[str]:
    """A database of its own, named ``<prefix>_<hex>``, dropped afterwards.

    Yields the name. One definition for every lifetime below (empty, the
    template, the worker's, a test's copy), which differ only in these arguments.
    """
    name = f"{prefix}_{uuid.uuid4().hex[:16]}"
    asyncio.run(_create_database(admin_url, name, template))
    try:
        yield name
    finally:
        asyncio.run(_drop_database(admin_url, name))


def _database_url(admin_url: str, name: str) -> str:
    base, _, _ = admin_url.rpartition("/")
    return f"{base}/{name}"


@pytest.fixture
def disposable_database(admin_database_url: str) -> Iterator[str]:
    """An empty database of its own, dropped afterwards.

    Per-test rather than shared because ``pytest-randomly`` reorders the suite:
    a migration test that downgrades a database another test expects at head
    fails only on some seeds, which is the worst kind of flake to diagnose.
    """
    with _scratch_database(admin_database_url, "test") as name:
        yield _database_url(admin_database_url, name)


def _alembic_config(url: str) -> Config:
    """An Alembic config pointed at ``url``.

    The URL travels on ``config.attributes``, which ``env.py`` prefers over the
    setting. Nothing here touches ``os.environ`` or the ``get_settings`` cache:
    a process-wide mutation would outlive the test that made it, and under
    ``pytest-randomly`` the test it then affects is different on every seed.
    """
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["dsn"] = url
    return config


@pytest.fixture
def make_alembic_config() -> Callable[[str], Config]:
    """Exposed as a fixture because ``tests`` is not an importable package.

    There is no ``tests/__init__.py``, and adding one to share a helper would
    change import semantics for every module in the suite. A fixture is the
    smaller change.
    """
    return _alembic_config


async def _terminate_connections(admin_url: str, name: str) -> None:
    """Close every other backend on ``name``.

    ``CREATE DATABASE ... TEMPLATE`` refuses while anything is connected to the
    template, so a template is cleared with this once the chain has run on it.
    """
    await run_sql(
        admin_url,
        # The timeout makes it wait until each backend has gone, not only signal it.
        "SELECT pg_terminate_backend(pid, 10000) FROM pg_stat_activity "
        "WHERE datname = $1 AND pid <> pg_backend_pid()",
        name,
    )


@pytest.fixture(scope="session")
def migrated_template(admin_database_url: str) -> Iterator[str]:
    """One database with the chain applied, built once and copied per test.

    **Why this exists.** Every database-backed test used to run the whole chain
    itself. Measured on this machine at thirteen revisions: 2.47s per test, and
    323 of 588 test functions pay it — an integration tier of roughly sixteen
    minutes. Worse than the number, the cost is ``chain length x test count``,
    so every migration added made every one of those tests slower, forever.

    ``CREATE DATABASE ... TEMPLATE`` copies at file level, which is flat in the
    length of the chain. The schema is still exactly what the migrations
    produce — triggers, CHECKs, partial and GiST indexes, enum types, extensions
    and all — because it *is* what they produced, copied. That is the property
    ``Base.metadata.create_all`` would have thrown away, and it is why this is a
    copy rather than a rebuild.

    Session-scoped, and nothing hands out this URL: a test connecting to the
    template would block the copy for whatever ran next.
    """
    with _scratch_database(admin_database_url, "tmpl") as name:
        command.upgrade(_alembic_config(_database_url(admin_database_url, name)), "head")
        # `env.py` opens its own connection and closes it, but the copy fails
        # outright if even one survives, so this is asserted rather than assumed.
        asyncio.run(_terminate_connections(admin_database_url, name))
        yield name


@pytest.fixture
def migrated_database(admin_database_url: str, migrated_template: str) -> Iterator[str]:
    """A database of its own, copied from the migrated template, dropped afterwards.

    What an ``ISOLATED_DB`` test's ``db_engine`` is on, and what a test that
    opens its own connections asks for by name. The isolation
    ``disposable_database`` documents holds here too.

    ``disposable_database`` is deliberately *not* used here: it yields an empty
    database, and this one is born with the schema already in it. That fixture
    stays exactly as it was for ``test_migrations.py``, which tests the chain
    itself and must keep running it from nothing.
    """
    with _scratch_database(admin_database_url, "test", migrated_template) as name:
        yield _database_url(admin_database_url, name)


class RevisionTemplates:
    """One migrated database per revision a migration test starts from, per worker.

    **Why.** A migration test upgrades an empty database to the revision before
    the one it tests, seeds rows, then runs that migration. Running the chain to
    get there cost up to six seconds a test, for a state that is the same every
    time. Each revision's state is built here once, and every later test copies
    it with ``CREATE DATABASE ... TEMPLATE``, as ``migrated_template`` does for
    head.

    A revision is built from the nearest one already built below it, so a
    worker runs the chain about once in all, not once per revision. The state is
    exactly what the chain produces, because the chain produced it.
    """

    def __init__(self, admin_url: str) -> None:
        self._admin_url = admin_url
        self._script = ScriptDirectory.from_config(_alembic_config(admin_url))
        self._built: dict[str, str] = {}

    def template(self, revision: str) -> str:
        """The template database at ``revision`` (an id or ``head``), built if new."""
        target = self._script.get_revision(revision).revision
        if target in self._built:
            return self._built[target]
        below = (r.revision for r in self._script.iterate_revisions(target, "base"))
        start = next((r for r in below if r in self._built), None)
        name = f"rev_{uuid.uuid4().hex[:16]}"
        asyncio.run(_create_database(self._admin_url, name, self._built[start] if start else None))
        try:
            command.upgrade(_alembic_config(_database_url(self._admin_url, name)), target)
            asyncio.run(_terminate_connections(self._admin_url, name))
        except BaseException:
            asyncio.run(_drop_database(self._admin_url, name))
            raise
        self._built[target] = name
        return name

    def drop_all(self) -> None:
        for name in self._built.values():
            asyncio.run(_drop_database(self._admin_url, name))


@pytest.fixture(scope="session")
def revision_templates(admin_database_url: str) -> Iterator[RevisionTemplates]:
    templates = RevisionTemplates(admin_database_url)
    try:
        yield templates
    finally:
        templates.drop_all()


@pytest.fixture
def migrate_to(
    admin_database_url: str, revision_templates: RevisionTemplates
) -> Callable[[str, str], None]:
    """``migrate_to(disposable_database, REVISION)``: the chain applied, copied in.

    The same as ``command.upgrade(make_alembic_config(url), REVISION)`` on the
    empty database ``disposable_database`` yields, and only that: the database
    is replaced by a copy of the revision's template under the same name, so the
    URL the test holds keeps working. Refuses a database the chain has touched,
    since replacing it would discard what the test put there.

    A test of the chain itself (from nothing, or back to nothing) keeps calling
    ``command.upgrade`` on ``disposable_database``.
    """

    def migrate(url: str, revision: str) -> None:
        if not asyncio.run(run_sql(url, "SELECT to_regclass('alembic_version') IS NULL")):
            raise AssertionError(f"migrate_to wants an empty database; {url} has been migrated")
        name = url.rpartition("/")[2]
        template = revision_templates.template(revision)
        asyncio.run(_drop_database(admin_database_url, name))
        asyncio.run(_create_database(admin_database_url, name, template))

    return migrate


@pytest.fixture(scope="session")
def worker_database(admin_database_url: str, migrated_template: str) -> Iterator[str]:
    """One migrated database per xdist worker, which ``db_engine`` rolls back into.

    **Nothing commits here.** Every test's work is a savepoint in a transaction
    that is rolled back, so the next test finds the database as the migrations
    left it. **Enforced, not assumed:** the database defaults to read-only, and
    only ``db_engine``'s own transaction is opened read-write, so a script or a
    second engine that reached this database and wrote would fail the test
    instead of leaving rows behind for the next one.
    """
    with _scratch_database(admin_database_url, "work", migrated_template) as name:
        asyncio.run(
            run_sql(
                admin_database_url,
                f'ALTER DATABASE "{name}" SET default_transaction_read_only = on',
            )
        )
        yield _database_url(admin_database_url, name)


#: The marker for a test that needs a database of its own rather than a
#: rolled-back transaction on the shared one: it asserts ``now()`` moves, opens
#: a second connection or races two, runs DDL, needs a real COMMIT seen, or
#: reads a query plan (the shared database's planner statistics are not a fresh one's).
#: ``tests/savepoint.py`` says why none of those can be rolled back.
ISOLATED_DB = "isolated_db"


@dataclass(frozen=True)
class DatabaseTarget:
    """Where ``db_engine`` points, and whether that database is the test's own."""

    url: str
    own: bool


@pytest.fixture
def db_target(request: pytest.FixtureRequest) -> DatabaseTarget:
    """The shared worker database, or a copy of the test's own when it needs one.

    A copy for ``ISOLATED_DB``, and for a test that asks for
    ``migrated_database`` too: that test opens connections to the URL itself,
    so its engine has to be on the same database. Sync, because the copy is
    made with ``asyncio.run``, which cannot run inside ``db_engine``'s loop.
    """
    if request.node.get_closest_marker(ISOLATED_DB) or "migrated_database" in request.fixturenames:
        return DatabaseTarget(request.getfixturevalue("migrated_database"), own=True)
    return DatabaseTarget(request.getfixturevalue("worker_database"), own=False)


@pytest_asyncio.fixture
async def db_engine(db_target: DatabaseTarget) -> AsyncIterator[AsyncEngine]:
    """An engine on a migrated database whose changes do not outlive the test.

    By default every transaction is a savepoint in one rolled back at teardown
    (``tests/savepoint.py``): no database is copied or dropped per test. An
    ``ISOLATED_DB`` test gets a plain engine on a copy of its own instead.

    ``Settings`` is constructed directly rather than read from the environment,
    so this fixture neither depends on nor disturbs the process environment.
    """
    settings = settings_on(db_target.url)
    if not db_target.own:
        async with rolled_back_engine(settings, db_target.url) as engine:
            yield engine
        return
    engine = create_database_engine(settings)
    try:
        yield engine
    finally:
        await engine.dispose()


# --------------------------------------------------------------------------
# One way to make a user, for every test that needs one
#
# Lives here rather than in a test module because every tier needs it, which is
# the extract-on-the-second-occurrence case non-negotiable #8 names. Until #454
# some sixty suites wrote their own `INSERT INTO users`; a new required column
# or a changed default had to be found in each by hand. The hazard is specific
# rather than aesthetic: a private copy that supplied its own `id` would keep
# passing after somebody removed the `uuid_generate_v7()` default, and nothing
# would say so. One definition, one behaviour.
# --------------------------------------------------------------------------


async def give_mentee_answers(conn: AsyncConnection, user_id: uuid.UUID) -> None:
    """Every answer a mentee owes to finish onboarding (decision 261): a live
    help area, an origin country, a degree goal and a field of study.

    Expects the profile and goal rows to exist. The one fixture for "a mentee
    who finished the questions", so a new requirement is added in one place.
    """
    await conn.execute(
        text(
            "UPDATE user_profiles SET origin_country_id = "
            "(SELECT id FROM countries ORDER BY code LIMIT 1) WHERE user_id = :u"
        ),
        {"u": user_id},
    )
    await conn.execute(
        text(
            "UPDATE mentee_goals SET field_of_study = 'Computer Science', degree_goal_id = "
            "(SELECT id FROM degree_levels ORDER BY slug LIMIT 1) WHERE user_id = :u"
        ),
        {"u": user_id},
    )
    await conn.execute(
        text(
            "INSERT INTO mentee_goal_needs (user_id, service_offering_id) "
            "SELECT :u, id FROM service_offerings WHERE is_active ORDER BY slug LIMIT 1"
        ),
        {"u": user_id},
    )


async def add_qualified_invite(
    conn: AsyncConnection, user_id: uuid.UUID, *, invitee_email: str | None = None
) -> uuid.UUID:
    """An invite of theirs that qualified: their invitee finished onboarding,
    which raises their credit level to 2 (decision 308). Returns the referral."""
    referral: uuid.UUID = (
        await conn.execute(
            text(
                "INSERT INTO referrals (referrer_id, code, invitee_email, signed_up_at, "
                "qualified_at) VALUES (:u, :c, :e, now(), now()) RETURNING id"
            ),
            {"u": user_id, "c": uuid.uuid4().hex, "e": invitee_email},
        )
    ).scalar_one()
    return referral


class _Default(Enum):
    PLACEHOLDER = auto()


#: `add_user`'s default: a placeholder handle, as every account gets at first
#: sign-in (#684). Pass ``slug=None`` for an account with none (a handle test).
#: An enum member, so ``slug`` stays type-checked as ``str | None`` otherwise.
PLACEHOLDER: Final = _Default.PLACEHOLDER
#: The default's type, for helpers that pass ``slug`` through.
Placeholder = Literal[_Default.PLACEHOLDER]


def legacy_id() -> str:
    """A fresh legacy app record id (``<13 digits>x<digits>``), as old links carry."""
    return f"{1_700_000_000_000 + uuid.uuid4().int % 10**12}x{uuid.uuid4().int % 10**18}"


async def add_user(
    conn: AsyncConnection,
    email: str,
    *,
    slug: str | Placeholder | None = PLACEHOLDER,
    deleted_at: datetime | None = None,
    auth_id: uuid.UUID | None = None,
    first_name: str | None = None,
    last_name: str | None = None,
    primary_role: str | None = None,
    timezone: str | None = None,
    legacy_bubble_id: str | None = None,
    last_active_at: datetime | None = None,
    created_at: datetime | None = None,
) -> uuid.UUID:
    """Insert a user and return the id the database generated.

    The id is **not** supplied. ADR 0014 made it ours and gave it back its
    ``uuid_generate_v7()`` default, so letting the column fill itself is both
    what production does and a standing check that the default is still there —
    a test that passed its own id would keep passing after somebody removed it.

    A column left as ``None`` is not named, so it takes the schema's default
    (`mentee`, `UTC`, `now()`, or null). ``auth_id`` left null is the state
    every migrated user starts in; `factories.token_for` gives them one.
    """
    placeholder = slug is PLACEHOLDER
    columns = {
        "email": email,
        "slug": placeholder_slug(random_token(8)) if placeholder else slug,
        "slug_is_placeholder": True if placeholder else None,
        "deleted_at": deleted_at,
        "auth_id": auth_id,
        "first_name": first_name,
        "last_name": last_name,
        "primary_role": primary_role,
        "timezone": timezone,
        "legacy_bubble_id": legacy_bubble_id,
        "last_active_at": last_active_at,
        "created_at": created_at,
    }
    named = {column: value for column, value in columns.items() if value is not None}
    # The names come from the signature above, never from a caller's string.
    statement = (
        f"INSERT INTO users ({', '.join(named)}) "  # noqa: S608
        f"VALUES ({', '.join(':' + column for column in named)}) RETURNING id"
    )
    created = await conn.execute(text(statement), named)
    return uuid.UUID(str(created.scalar_one()))


#: The shared test wrap edition's key (decision 379). A year has one edition of
#: each kind, so suites sharing a database share this one rather than each
#: making their own. **The 2020 mentor letter is this edition's alone, and no
#: test may change it**: a test that needs a status or switches makes its own
#: edition in another year.
TEST_WRAP_EDITION = "test_wraps"


#: One row of each per-mentor wrap table, binding ``:edition`` and ``:mentor``.
WRAP_ROWS: Final = {
    "mentor_wrap_content": "INSERT INTO mentor_wrap_content "
    "(edition_id, mentor_id, content, content_version) VALUES (:edition, :mentor, '{}', 'v1')",
    "mentor_wrap_state": "INSERT INTO mentor_wrap_state (edition_id, mentor_id) "
    "VALUES (:edition, :mentor)",
    "mentor_wrap_overrides": "INSERT INTO mentor_wrap_overrides (edition_id, mentor_id) "
    "VALUES (:edition, :mentor)",
}


async def execute_sql(
    engine: AsyncEngine,
    statement: str,
    params: Mapping[str, object] | None = None,
    /,
    **named: object,
) -> None:
    """Run one statement in a transaction of its own, binding ``params`` and ``named``.

    For a test's own setup and teardown on the engine under test. A database
    reached by URL rather than by engine goes through `savepoint.run_sql`.
    """
    async with engine.begin() as conn:
        await conn.execute(text(statement), {**(params or {}), **named})


async def scalar(engine: AsyncEngine, sql: str, /, **params: object) -> Any:
    """The one row's one value, on the engine under test. No row is an error, so
    a deleted row cannot pass for a column that was cleared."""
    async with engine.connect() as conn:
        return (await conn.execute(text(sql), params)).scalar_one()


async def grant_admin(
    conn: AsyncConnection, user_id: uuid.UUID, role: str = "super_admin", *, revoked: bool = False
) -> None:
    """Give ``user_id`` an admin grant of ``role``, live or already ``revoked``.

    Two whole statements rather than one interpolated: `now()` is SQL, not a
    bind value, and an f-string here is what ruff's S608 exists to stop.
    """
    statement = (
        "INSERT INTO admin_users (user_id, admin_role, revoked_at) VALUES (:u, :r, now())"
        if revoked
        else "INSERT INTO admin_users (user_id, admin_role) VALUES (:u, :r)"
    )
    await conn.execute(text(statement), {"u": user_id, "r": role})


async def add_wrap_edition(conn: AsyncConnection) -> uuid.UUID:
    """The shared test mentor-letter edition, made once, and its id."""
    await conn.execute(
        text(
            "INSERT INTO wrap_editions (key, kind, year, window_start, window_end, "
            "audience_rule, design_version) VALUES (:key, 'mentor_letter', 2020, "
            "'2020-01-01T00:00:00Z', '2021-01-01T00:00:00Z', 'held_session', 'v1') "
            "ON CONFLICT DO NOTHING"
        ),
        {"key": TEST_WRAP_EDITION},
    )
    found = await conn.execute(
        text("SELECT id FROM wrap_editions WHERE key = :key"), {"key": TEST_WRAP_EDITION}
    )
    return uuid.UUID(str(found.scalar_one()))


# --------------------------------------------------------------------------
# One canonical Bubble user record, for every suite that needs one
#
# Second consumer, so it moves here — the same reason `add_user` did. A private
# copy would drift on exactly the fields a transform reads, and the divergence
# would look like a difference in the code under test.
# --------------------------------------------------------------------------

USER_ID = "1701974206179x877854702892984200"
PROFILE_ID = "1761272910139x746213933324959700"


def user(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "bubble_id": USER_ID,
        "email": "sakiratu@example.com",
        ROLE_FIELD: "Mentor",
        "UserTimezonID": "Africa/Lagos",
        "created_at": "2023-12-07T18:36:46.179Z",
        "modified_at": "2025-11-06T11:52:41.383Z",
        "User-last-onboarding-step": "5",
        "registration completed ": "2023-12-07T18:38:28.221Z",
        "👤Personal Info": PROFILE_ID,
        "Registration format": "Email",
        "provider_identities": {},
    }
    return base | overrides


# --------------------------------------------------------------------------
# Provisioning: one Supabase double, and one representation of its paging
#
# There were three copies of "how GoTrue answers a list request" — one in the
# integration suite, one in the unit suite, one in the stress harness — and all
# three omitted `per_page`, which is why a client asking for a single row passed
# every test while permanently stranding any user whose address is a substring of
# a newer one. The third copy was written as the *fix* for that defect and had it
# too. The paging rule now exists once.
#
# These live in the root conftest rather than beside either suite because
# `tests/` has no `__init__.py`; a fixture is the sanctioned way to share a
# helper across files here, which is the same reason `make_alembic_config` is one.
# --------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def gotrue_page(rows: list[dict[str, str]], request: httpx.Request) -> httpx.Response:
    """Slice an ordered result set the way GoTrue's admin list endpoint does.

    Newest-first is the caller's job; paging is this function's. A short page
    means "no more", which is the signal the client stops on.
    """
    page = int(request.url.params.get("page", 1))
    per_page = int(request.url.params.get("per_page", 50))
    start = (page - 1) * per_page
    return httpx.Response(200, json={"users": rows[start : start + per_page]})


class FakeSupabase:
    """Enough of the Admin API to be re-run against.

    Stateful rather than a stub sequence, because every property worth testing
    here is about what a *second* run does: it must cost nothing, find what the
    first run created, and never make a second account for one address.

    ``fail_for`` makes one address error, which is how "a bad user does not end
    the run" is tested without waiting for a real one.
    """

    def __init__(self, *, fail_for: str | None = None) -> None:
        self.accounts: dict[str, uuid.UUID] = {}
        self.creates: list[str] = []
        self.lookups: list[str] = []
        self.fail_for = fail_for

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return self._create(request)
        # `GET /admin/users` is a search; `GET /admin/users/{id}` is a fetch.
        tail = request.url.path.rsplit("/", 1)[-1]
        return self._find(request) if tail == "users" else self._get(tail)

    def _create(self, request: httpx.Request) -> httpx.Response:
        email = json.loads(request.content)["email"]
        self.creates.append(email)
        if email == self.fail_for:
            return httpx.Response(500, json={"msg": "boom"})
        if email in self.accounts:
            return httpx.Response(422, json={"error_code": "email_exists"})
        self.accounts[email] = uuid.uuid4()
        return httpx.Response(200, json={"id": str(self.accounts[email]), "email": email})

    def _find(self, request: httpx.Request) -> httpx.Response:
        needle = request.url.params.get("filter", "")
        self.lookups.append(needle)
        if needle == self.fail_for:
            return httpx.Response(500, json={"msg": "boom"})
        # Substring match, newest-first — insertion order reversed stands in for
        # age. Both halves matter: the substring is what makes a one-row page
        # return the wrong account, and newest-first is what puts it there.
        matches = [
            {"id": str(identifier), "email": address}
            for address, identifier in reversed(list(self.accounts.items()))
            if needle in address
        ]
        return gotrue_page(matches, request)

    def _get(self, identifier: str) -> httpx.Response:
        for address, known in self.accounts.items():
            if str(known) == identifier:
                return httpx.Response(200, json={"id": identifier, "email": address})
        return httpx.Response(404)

    def client(self) -> SupabaseAdminClient:
        return SupabaseAdminClient(
            base_url="https://project.supabase.co",
            service_role_key="test-key",
            client=httpx.Client(transport=httpx.MockTransport(self.handle)),
            sleep=lambda _: None,
        )


@pytest.fixture
def fake_supabase() -> type[FakeSupabase]:
    """The stateful Admin API double, as a class so a test can configure it."""
    return FakeSupabase


@pytest.fixture
def gotrue_paging() -> Callable[[list[dict[str, str]], httpx.Request], httpx.Response]:
    """The paging rule alone, for tests that script responses rather than state."""
    return gotrue_page


@pytest.fixture
def provision_script() -> ModuleType:
    """``scripts/provision_auth.py``, which is a script rather than a module."""
    spec = importlib.util.spec_from_file_location(
        "provision_auth", PROJECT_ROOT / "scripts" / "provision_auth.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def dev_token_script() -> ModuleType:
    """``scripts/dev_token.py``, loaded by path for the reason above."""
    spec = importlib.util.spec_from_file_location(
        "dev_token", PROJECT_ROOT / "scripts" / "dev_token.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def common_languages_migration() -> ModuleType:
    """The migration holding the `is_common` seed.

    Loaded by path for the reason `provision_script` is: a revision filename
    starts with a date and is not an importable module name. The point is to
    compare the literal that shipped against what actually landed in the table —
    the first version of that literal was six codes wrong, because it was
    written out by hand rather than pasted from the derivation script.
    """
    path = next((PROJECT_ROOT / "migrations" / "versions").glob("*_common_lang_*.py"))
    spec = importlib.util.spec_from_file_location("common_languages_migration", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest_asyncio.fixture
async def store(db_engine: AsyncEngine) -> ProvisioningStore:
    """The provisioning store, bound to this test's disposable database."""
    return ProvisioningStore(db_engine, settings=Settings(_env_file=None))


# ---------------------------------------------------------------------------
# images and storage
# ---------------------------------------------------------------------------
#
# **Real encoded images, not header bytes.** The migration and the upload
# endpoint both decode what they are given now, so a JFIF magic number followed
# by zeroes is refused rather than stored — which is correct behaviour and was
# how the first version of this suite reported a bug in the code that was in the
# fixture. `Image.new` costs microseconds at these sizes.

SUPABASE_URL = "https://project.supabase.co"
STORAGE_BUCKET = "profile-images"

#: A GPS position, in the EXIF rational form a phone actually writes. Nairobi.
_GPS = {
    1: "S",
    2: (1.0, 17.0, 0.0),
    3: "E",
    4: (36.0, 49.0, 0.0),
}


def image_bytes(fmt: str = "JPEG", size: tuple[int, int] = (40, 30), *, gps: bool = False) -> bytes:
    """One real image, encoded. ``gps`` writes the coordinates a camera would."""
    buffer = io.BytesIO()
    image = Image.new("RGB", size, (10, 120, 200))
    if gps:
        exif = Image.Exif()
        exif[0x8825] = _GPS
        image.save(buffer, format=fmt, exif=exif)
    else:
        image.save(buffer, format=fmt)
    return buffer.getvalue()


#: The smallest thing every reader accepts as a PDF: its magic number.
PDF_BYTES = b"%PDF-1.7\n1 0 obj << /Type /Catalog >> endobj\n%%EOF\n"
WORD_MAIN = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"


def docx_bytes(
    *,
    main: str = WORD_MAIN,
    main_part: str = "/word/document.xml",
    overrides: tuple[tuple[str, str], ...] = (),
    defaults: tuple[tuple[str, str], ...] = (),
    parts: tuple[str, ...] = ("word/document.xml",),
    extra_entries: int = 0,
) -> bytes:
    """A zip shaped like a Word document, down to the part that says so.

    ``main`` is the content type `[Content_Types].xml` declares for
    ``main_part``, so a macro-enabled `.docm` or a spreadsheet is one argument
    away. ``overrides`` adds further `(PartName, ContentType)` declarations —
    which is how a decoy Word declaration is planted on some other part.
    ``defaults`` adds `(Extension, ContentType)` declarations, the other way a
    package gives a part its type.
    """
    declared = [(main_part, main), *overrides]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/'
            'package/2006/content-types">'
            + "".join(
                f'<Default Extension="{extension}" ContentType="{kind}"/>'
                for extension, kind in defaults
            )
            + "".join(
                f'<Override PartName="{name}" ContentType="{kind}"/>' for name, kind in declared
            )
            + "</Types>",
        )
        for part in parts:
            archive.writestr(part, "<w:document/>")
        for index in range(extra_entries):
            archive.writestr(f"word/media/{index}.xml", "")
    return buffer.getvalue()


class FakeStorage:
    """Enough of Supabase Storage to be re-run against.

    Method-aware, because delete is now part of the contract: an upload that
    counted a `DELETE` as an upload would report every replacement as two
    objects and hide a cleanup that never ran.
    """

    def __init__(
        self,
        *,
        bucket_exists: bool = True,
        upload_fails: bool | str = False,
        delete_fails: str | None = None,
        bucket: str = STORAGE_BUCKET,
    ) -> None:
        self.bucket = bucket
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.uploads: list[str] = []
        self.deletes: list[str] = []
        self.bucket_exists = bucket_exists
        #: ``True`` answers an upload with a 500; ``"lost"`` stores it, then
        #: never answers.
        self.upload_fails = upload_fails
        #: ``"status"`` answers a delete with a 500; ``"transport"`` never
        #: answers — the two ways a cleanup after a commit can fail.
        self.delete_fails = delete_fails

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/storage/v1/bucket/"):
            return httpx.Response(200 if self.bucket_exists else 404, json={})
        path = request.url.path.split(f"/storage/v1/object/{self.bucket}/", 1)[-1]
        if request.method == "GET":
            if path not in self.objects:
                return httpx.Response(404, json={})
            return httpx.Response(200, content=self.objects[path][0])
        if request.method == "DELETE":
            self.deletes.append(path)
            if self.delete_fails == "transport":
                raise httpx.ConnectTimeout("storage did not answer", request=request)
            if self.delete_fails == "status":
                return httpx.Response(500, json={"message": "storage is down"})
            if path not in self.objects:
                return httpx.Response(404, json={})
            del self.objects[path]
            return httpx.Response(200, json={})
        if self.upload_fails is True:
            return httpx.Response(500, json={"message": "storage is down"})
        self.uploads.append(path)
        self.objects[path] = (request.content, request.headers.get("Content-Type", ""))
        if self.upload_fails == "lost":
            raise httpx.ReadTimeout("storage did not answer", request=request)
        return httpx.Response(200, json={"Key": path})


def storage_for(fake: FakeStorage) -> SupabaseStorage:
    """The **real** adapter over a fake transport. A hand-written stand-in would
    test the stand-in, and the retry and status handling are the parts that
    have been wrong before."""
    return SupabaseStorage(
        base_url=SUPABASE_URL,
        service_role_key="test-key",
        bucket=fake.bucket,
        client=httpx.Client(transport=httpx.MockTransport(fake.handle)),
        sleep=lambda _: None,
    )


# ---------------------------------------------------------------------------
# a real HTTP server, for `tests/e2e/`
# ---------------------------------------------------------------------------
#
# **These live here rather than in `tests/e2e/conftest.py`, and that is not a
# style choice.** `tests/` has no `__init__.py`, so pytest prepends each
# conftest's directory to `sys.path` — and a second `conftest.py` anywhere under
# `tests/` shadows this one for every `from conftest import ...` in the suite.
# Adding one broke collection of **thirteen** integration modules, none of which
# were running when the new tests were run on their own.
#
# The rest of this file already follows the same rule for the same reason.

#: How long to wait for a server to come up before calling it a failure.
#:
#: Bounded on purpose. Polling ``server.started`` without a deadline turns a
#: startup error into a hung suite, which is far harder to diagnose than a
#: failed assertion — and on a loaded CI runner "slow" and "broken" look
#: identical until one of them is given a limit.
STARTUP_TIMEOUT = 20.0
SHUTDOWN_TIMEOUT = 10.0


@dataclass(frozen=True, slots=True)
class LiveServer:
    """Where a running server can be reached."""

    host: str
    port: int

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def connect(self, timeout: float = 20.0) -> socket.socket:
        """A raw socket, because these tests write the request bytes themselves.

        An HTTP client would normalise exactly what is under test: it adds a
        `Content-Length`, it refuses to send a body that contradicts one, and it
        decides on its own whether to chunk.
        """
        return socket.create_connection((self.host, self.port), timeout=timeout)


def serve(app: ASGIApp) -> Iterator[LiveServer]:
    """Run ``app`` on an ephemeral port until the caller is done with it.

    **Port 0, then read back what was assigned.** Choosing a number is the
    classic CI flake: a runner has other things on it, and a collision fails a
    test for a reason that has nothing to do with the code.
    """
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=0,
        log_level="error",
        lifespan="on",
        # **Without this the session never ends.** A graceful shutdown waits for
        # open connections, and these tests deliberately leave some in that
        # state: the middleware refuses mid-body and stops reading, so the
        # client's half of the connection is still there when the fixture tears
        # down. Measured — the first version hung until the join timed out and
        # then raised "the test server did not shut down".
        timeout_graceful_shutdown=1,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True, name="e2e-uvicorn")
    thread.start()

    deadline = threading.Event()
    waited = 0.0
    while not server.started:
        if not thread.is_alive():
            raise RuntimeError("the test server thread exited before it started serving")
        if waited >= STARTUP_TIMEOUT:
            raise RuntimeError(f"the test server did not start within {STARTUP_TIMEOUT}s")
        deadline.wait(0.05)
        waited += 0.05

    # `started` is set once the sockets are bound, so the assigned port is
    # readable from here and not before.
    sockets = [bound for server_instance in server.servers for bound in server_instance.sockets]
    if not sockets:
        raise RuntimeError("the test server started with no bound socket")
    host, port = sockets[0].getsockname()[:2]

    try:
        yield LiveServer(host=host, port=int(port))
    finally:
        # Explicit, and joined. A leaked server thread does not fail this run —
        # it fails whichever run comes next, which is the worst way to find out.
        server.should_exit = True
        thread.join(timeout=SHUTDOWN_TIMEOUT)
        if thread.is_alive():
            # Graceful did not finish. Take the connections down and give it one
            # more chance before failing, so a slow shutdown is not reported as
            # the same problem as a stuck one.
            server.force_exit = True
            thread.join(timeout=SHUTDOWN_TIMEOUT)
        if thread.is_alive():
            raise RuntimeError("the test server did not shut down")


@pytest.fixture(scope="session")
def live_server() -> Iterator[LiveServer]:
    """The real application, over real HTTP. Started once for the session.

    Session-scoped because startup is the only expensive part; the probes
    themselves are milliseconds. Nothing here mutates state another test could
    inherit — no database is wired in, and the body ceiling holds no state.
    """
    yield from serve(create_app(Settings(_env_file=None)))


async def _drain(scope: dict, receive, send) -> None:
    """Read the whole body, then answer. Nothing else."""
    if scope["type"] != "http":
        return
    read = 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return
        read += len(message.get("body", b""))
        if not message.get("more_body", False):
            break
    body = str(read).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [
                (b"content-type", b"text/plain"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


@pytest.fixture(scope="session")
def live_probe_server() -> Iterator[LiveServer]:
    """`BodyLimitMiddleware` over real HTTP, with a downstream that reads.

    **Why this is not the real application.** Measured, and it corrected the plan
    for this file: an untokened request to a real route is refused by
    authorization *before anything reads the body*, so the counted half of the
    ceiling never fires and the answer is 401. That is the better outcome — the
    request is rejected earlier and more cheaply — but it means the real
    application cannot exercise the count without a token, and a token needs a
    database, which this tier deliberately does not have.

    So the subject here is the middleware in its real ASGI position, over a real
    server, with the smallest possible thing behind it. The count on the real
    application, with a token, is covered in `tests/integration/`.
    """
    yield from serve(BodyLimitMiddleware(_drain))


#: What a test mentee is funded with. Generous on purpose: a test asserting a
#: booking should fail on the thing it is about, never on running out of
#: credits three bookings in.
TEST_CREDITS = 20


async def finish_onboarding(conn: Any, user_id: Any) -> None:
    """Mark a user's onboarding finished, which booking requires (the booking
    gate, owner 2026-10-18). Idempotent; keeps an existing `completed_at`."""
    await conn.execute(
        text(
            "INSERT INTO user_onboarding (user_id, completed_at) VALUES (:u, now()) "
            "ON CONFLICT (user_id) DO UPDATE SET completed_at = "
            "COALESCE(user_onboarding.completed_at, EXCLUDED.completed_at)"
        ),
        {"u": user_id},
    )


async def move_credits(
    conn: Any,
    user_id: Any,
    lot_id: Any,
    *,
    delta: int,
    reason: str,
    session_id: Any = None,
    at: datetime | None = None,
) -> Any:
    """One ledger row on an existing lot, **and the lot's balance moved by it**,
    in one statement pair as the writers do. Returns the row's id.

    The one way a test moves credits on a lot it already holds. `at` defaults
    to `clock_timestamp()`, which is later than the `now()` a grant in the
    same transaction carries.
    """
    row_id = (
        await conn.execute(
            text(
                "INSERT INTO credit_transactions "
                "(user_id, credit_lot_id, delta, reason, session_id, created_at) "
                "VALUES (:u, :lot, :d, :reason, :session, "
                "COALESCE(CAST(:at AS timestamptz), clock_timestamp())) RETURNING id"
            ),
            {
                "u": user_id,
                "lot": lot_id,
                "d": delta,
                "reason": reason,
                "session": session_id,
                "at": at,
            },
        )
    ).scalar_one()
    await conn.execute(
        text(
            "UPDATE credit_lots SET quantity_remaining = quantity_remaining + :d "
            "WHERE id = :lot AND user_id = :u"
        ),
        {"u": user_id, "lot": lot_id, "d": delta},
    )
    return row_id


async def add_lot(
    conn: Any,
    user_id: Any,
    *,
    source: str = "opening_balance",
    granted: int = TEST_CREDITS,
    remaining: int | None = None,
    expires_at: datetime | None = None,
    reason: str = "grant",
    session_id: Any = None,
    granted_at: datetime | None = None,
    spent_on: Any = None,
    spent_at: datetime | None = None,
) -> Any:
    """A credit lot **and the ledger rows that explain it**, as the writers
    leave them. The one way a test writes a lot; returns its id.

    **The creation row always.** A lot without one is a balance that rose with
    nothing saying why, the state D8 chose a ledger over a counter to prevent.
    It grants `granted` under `reason`: `grant` by default, or a refund's
    reason with the `session_id` it names, which is how a refund lot links to
    the lot it replaces. The lot and the row are stamped `granted_at` when
    given.

    **A lot is born full**, and `remaining` below `granted` spends the rest
    through :func:`move_credits`, so the ledger sums to `remaining`:

    - with `spent_on`, one `session_booked` debit of one credit per credit
      spent, naming that session, as the booking writer does;
    - without it, one `lot_expired` row for the difference. With `remaining`
      0 that is the expiry sweep's own row. **With `remaining` above 0 no
      writer produces it**: it stands in for spends that had a session, for a
      test that has none to name.

    **The debit comes after the grant.** It defaults to one second after
    `granted_at`, or to `clock_timestamp()` when the grant is at transaction
    time; a `spent_at` needs a `granted_at` before it, so the two cannot
    invert. Two rows sharing a `created_at` sort by `id`, random within a
    millisecond.
    """
    left = granted if remaining is None else remaining
    if spent_on is not None and left == granted:
        raise ValueError("spent_on names a session, but remaining spends nothing")
    if spent_at is not None and (granted_at is None or spent_at <= granted_at):
        raise ValueError("spent_at needs an earlier granted_at")
    if spent_at is None and granted_at is not None:
        spent_at = granted_at + timedelta(seconds=1)
    lot_id = (
        await conn.execute(
            text(
                "INSERT INTO credit_lots (user_id, source, quantity_granted, "
                "quantity_remaining, expires_at, created_at) "
                "VALUES (:u, :s, :g, :g, :e, COALESCE(CAST(:at AS timestamptz), now())) "
                "RETURNING id"
            ),
            {"u": user_id, "s": source, "g": granted, "e": expires_at, "at": granted_at},
        )
    ).scalar_one()
    await conn.execute(
        text(
            "INSERT INTO credit_transactions "
            "(user_id, credit_lot_id, delta, reason, session_id, created_at) "
            "VALUES (:u, :lot, :d, :reason, :session, "
            "COALESCE(CAST(:at AS timestamptz), now()))"
        ),
        {
            "u": user_id,
            "lot": lot_id,
            "d": granted,
            "reason": reason,
            "session": session_id,
            "at": granted_at,
        },
    )
    if spent_on is not None:
        for _ in range(granted - left):
            await move_credits(
                conn,
                user_id,
                lot_id,
                delta=-1,
                reason="session_booked",
                session_id=spent_on,
                at=spent_at,
            )
    elif left < granted:
        await move_credits(
            conn, user_id, lot_id, delta=left - granted, reason="lot_expired", at=spent_at
        )
    return lot_id


async def fund(
    conn: Any, user_id: Any, quantity: int = TEST_CREDITS, *, onboard: bool = True
) -> None:
    """Give a mentee credits so their bookings can be paid for, **and finish
    their onboarding**: together they are what booking requires, and a test
    that funds a mentee is a test that books. `onboard=False` for a test about
    the onboarding gate itself.

    **Explicit at every call site rather than an autouse fixture.** Funding
    every user automatically would make `test_booking_without_credits_is_refused`
    pass for the wrong reason — it would be asserting against a mentee who was
    silently topped up, and the refusal it exists to prove would never be
    reached.

    Takes a connection rather than an engine because every caller already has
    one open inside the transaction that just created the user, and funding in a
    second transaction would leave a window where the user exists unfunded.

    Never expires: the lot is `opening_balance`, which is the migration's source
    and the only one whose quantity is arbitrary. Using `monthly_free` would tie
    every test to the monthly grant and make raising it a test-wide edit.
    """
    await add_lot(conn, user_id, granted=quantity)
    if onboard:
        await finish_onboarding(conn, user_id)


async def fund_by_auth(conn: Any, auth_id: Any, quantity: int = TEST_CREDITS) -> None:
    """:func:`fund`, for a caller that has the Supabase id rather than ours.

    Several booking tests insert their mentee without capturing the returned
    id. Looking it up here keeps this a one-line change at those call sites.
    **Through `fund`, not beside it**: a second copy of the insert once
    skipped the ledger row `fund` writes.
    """
    user_id = (
        await conn.execute(text("SELECT id FROM users WHERE auth_id = :a"), {"a": auth_id})
    ).scalar_one()
    await fund(conn, user_id, quantity)


@pytest.fixture
def fresh_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Isolate the credit ladder's settings, on the way in **and on the way out**.

    Three things, and each was a real defect before it was one fixture:

    **The cache is cleared both sides.** `get_settings` is `lru_cache(maxsize=1)`,
    so a test that overrides a variable and clears the cache leaves the overridden
    `Settings` in it; `monkeypatch` restores the variable but nothing restores the
    cache. Watched failing: running `test_an_override_moves_the_grant` and then
    `test_credit_state.py` takes down two allowance tests against a leaked monthly
    grant of five.

    **The three `CREDIT_*` keys are unset on entry.** A test asserting "the
    defaults are what shipped" that only clears the cache is asserting something
    about the machine it runs on — `Settings()` reads the dotenv file, which the
    test app is deliberately isolated from — and would go red on a developer's
    box holding `CREDIT_MONTHLY_ALLOWANCE=5`.

    **One copy.** It existed in two shapes, in two files, differing in the half
    that mattered — which non-negotiable #8 calls a defect rather than a style
    question.
    """
    for key in (
        "CREDIT_STARTER_GRANT",
        "CREDIT_REFERRAL_UNLOCK_GRANT",
        "CREDIT_MONTHLY_ALLOWANCE",
    ):
        monkeypatch.delenv(key, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def default_ladder() -> CreditLadder:
    """The default ladder, for helpers outside a fixture's reach (settlement
    pays level top-ups and needs one passed along). The one construction; the
    `ladder` fixture returns it too.

    Built from explicit `Settings(_env_file=None)` rather than through
    `fresh_settings`: it never touches the process cache, so there is nothing to
    isolate. `fresh_settings` is for tests that deliberately override.
    """
    return credit_ladder(Settings(_env_file=None))


@pytest.fixture
def ladder() -> CreditLadder:
    """The default ladder, for the many tests that just need one to pass along."""
    return default_ladder()


@pytest.fixture
def door(api_client: httpx.AsyncClient) -> Any:
    """A room provider that mints tokens, and a calendar, wired onto the app.

    Shared by the meeting, door and presence suites, so it lives here rather
    than in one of them (one copy, non-negotiable #8). Imported lazily so this
    file adds no dependency for suites that never ask for it.
    """
    from tests.integration.meeting_fakes import FakeCalendar, FakeDoor

    rooms = FakeDoor()
    app = api_client._transport.app  # type: ignore[attr-defined]
    app.state.meeting_rooms = rooms
    app.state.calendar = FakeCalendar()
    return rooms


@pytest.fixture
def vendors(api_client: httpx.AsyncClient) -> Any:
    """Daily, Google and QStash stood in for, wired and recording (`Vendors`)."""
    from tests.integration.helpers.session_setups import Vendors

    return Vendors().wire(api_client)


@pytest.fixture(autouse=True)
def outbound_calls_stay_off_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """**Every adapter a test wires onto `app.state` refuses the event loop** (#370).

    Autouse and here, so no suite opts in and none can forget: a stand-in for
    Google, Daily, QStash, Loops or storage that is called on the loop thread
    fails the test, however many sync helpers the call went through. The why is
    in `tests/off_the_loop.py`.
    """
    from starlette.datastructures import State
    from tests.off_the_loop import ADAPTER_SEAMS, guarded, watched

    plain = State.__setattr__

    def guarding(self: State, key: str, value: Any) -> None:
        if key == "session_factory":
            value = watched(value)
        plain(self, key, guarded(key, value) if key in ADAPTER_SEAMS else value)

    monkeypatch.setattr(State, "__setattr__", guarding)


# --------------------------------------------------------------------------
# Sentry, recorded instead of sent: the observability and error-trial suites
# --------------------------------------------------------------------------


class Recording(Transport):
    """A Sentry transport that keeps each event instead of sending it."""

    events: ClassVar[list[dict[str, Any]]] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        event = envelope.get_event()
        if event is not None:
            Recording.events.append(event)


@pytest.fixture
def recording() -> Iterator[list[dict[str, Any]]]:
    Recording.events = []
    yield Recording.events
    sentry_sdk.get_client().close()
    sentry_sdk.init()  # no DSN: reporting off again for every later test
    structlog.contextvars.clear_contextvars()
