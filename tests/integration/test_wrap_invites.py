"""The Platform wrap invitation, from the ops command to the send (decision 379)."""

from __future__ import annotations

import datetime as dt
import hashlib
import random
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from pydantic import SecretStr
from scripts import wrap_edition as script
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from tests.integration.factories import add_session, applicant, approved

from app.core.config import Settings
from app.domain.messages import build_variables
from app.infra.db import wrap_email_state
from app.infra.db.outbox import drain
from app.infra.db.wrap_email_state import INVITE_KIND, REMINDER_KIND
from app.infra.etl.cli import EXIT_OK, EXIT_REFUSED

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

NOW = dt.datetime(2026, 12, 28, 9, 0, tzinfo=dt.UTC)
APP = "https://app.example.test"
PATH = "/wraps/platform_test"


def settings(migrated_database: str, **values: Any) -> Settings:
    base = Settings(
        _env_file=None,
        database_url=SecretStr(migrated_database),
        app_base_url=APP,
        platform_wrap_enabled=True,
        email_templates={
            "wrap_platform_invite": "emailit:tem_test",
            "wrap_platform_reminder": "emailit:tem_remind",
        },
    )
    return base.model_copy(update=values)


async def call(engine: AsyncEngine, config: Settings, *argv: str) -> int:
    return await script.run(
        engine, script.parser().parse_args(argv), now=NOW, app_base_url=APP, settings=config
    )


class Edition:
    def __init__(self, key: str, start: dt.datetime) -> None:
        self.key, self.start = key, start

    def invite(self, *extra: str) -> tuple[str, ...]:
        return ("invite", "--edition", self.key, "--path", PATH, *extra)


@pytest_asyncio.fixture
async def edition(db_engine: AsyncEngine, migrated_database: str) -> AsyncIterator[Edition]:
    """A live platform edition over one day no other test holds a session
    on, its email switched on; deleted after, with what it queued."""
    async with db_engine.connect() as conn:
        used = set(
            (await conn.execute(text("SELECT year FROM wrap_editions WHERE kind = 'platform'")))
            .scalars()
            .all()
        )
    year = random.choice([y for y in range(2021, 2101) if y not in used])  # noqa: S311
    key = f"t_{uuid.uuid4().hex[:12]}"
    day = dt.datetime(1977, 1, 1, tzinfo=dt.UTC) + dt.timedelta(days=random.randrange(3000))  # noqa: S311
    config = settings(migrated_database)
    steps = [
        ("create", "--key", key, "--kind", "platform", "--year", str(year),
         "--audience", "approved_mentor", "--design", "v2",
         "--window-start", day.date().isoformat(),
         "--window-end", (day + dt.timedelta(days=1)).date().isoformat()),
        ("status", "--edition", key, "--to", "preview"),
        ("status", "--edition", key, "--to", "live"),
        ("set-flag", "--edition", key, "entry_email=on"),
    ]  # fmt: skip
    for step in steps:
        assert await call(db_engine, config, *step) == EXIT_OK
    yield Edition(key, day)
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "DELETE FROM outbox_events WHERE entity_id = "
                "(SELECT id FROM wrap_editions WHERE key = :k)"
            ),
            {"k": key},
        )
        await conn.execute(text("DELETE FROM wrap_editions WHERE key = :k"), {"k": key})


async def queued(
    engine: AsyncEngine, key: str, email: str = "wrap_platform_invite"
) -> list[dict[str, Any]]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT o.payload, o.status FROM outbox_events o "
                "JOIN wrap_editions e ON e.id = o.entity_id "
                "WHERE e.key = :k AND o.event_type = :t"
            ),
            {"k": key, "t": email},
        )
        return [dict(row) for row in rows.mappings().all()]


def recipients(rows: list[dict[str, Any]]) -> list[uuid.UUID]:
    return sorted(uuid.UUID(row["payload"]["recipient_id"]) for row in rows)


async def people(engine: AsyncEngine, edition: Edition) -> dict[str, uuid.UUID]:
    """A dormant approved mentor, one who held a session in the window, an
    applicant, and an internal approved mentor."""
    tag = uuid.uuid4().hex[:8]
    found = {
        "dormant": await approved(engine, f"inv-dormant-{tag}"),
        "lettered": await approved(engine, f"inv-letter-{tag}"),
        "applicant": await applicant(engine, f"inv-applicant-{tag}"),
        "internal": await approved(engine, f"inv-internal-{tag}"),
    }
    await add_session(engine, found["lettered"], starts_at=edition.start + dt.timedelta(hours=10))
    async with engine.begin() as conn:
        await conn.execute(
            # An admin grant is what makes an account internal (decision 329).
            text("INSERT INTO admin_users (user_id, admin_role) VALUES (:u, 'super_admin')"),
            {"u": found["internal"]},
        )
    return found


async def test_a_dry_run_counts_and_queues_nothing(
    db_engine: AsyncEngine,
    migrated_database: str,
    edition: Edition,
    capsys: pytest.CaptureFixture[str],
) -> None:
    await people(db_engine, edition)
    capsys.readouterr()

    assert await call(db_engine, settings(migrated_database), *edition.invite()) == EXIT_OK

    out = dict(line.split() for line in capsys.readouterr().out.splitlines())
    assert int(out["would_queue"]) >= 1
    assert int(out["letter_mentors"]) == 1
    assert "@" not in "".join(out.values())
    assert await queued(db_engine, edition.key) == []


async def unsubscribe(engine: AsyncEngine, user: uuid.UUID, choice: str = "unsubscribed") -> None:
    """Record the mentor's latest Emailit choice (decision 381), an unsubscribe
    unless told otherwise."""
    async with engine.begin() as conn:
        email = await conn.scalar(text("SELECT email FROM users WHERE id = :u"), {"u": user})
        digest = hashlib.sha256(str(email).strip().lower().encode()).digest()
        await conn.execute(
            text(
                "INSERT INTO marketing_choices (address_hash, choice, chosen_at) "
                "VALUES (:h, :c, now())"
            ),
            {"h": digest, "c": choice},
        )


async def test_apply_invites_every_approved_mentor_once(
    db_engine: AsyncEngine,
    migrated_database: str,
    edition: Edition,
    capsys: pytest.CaptureFixture[str],
) -> None:
    found = await people(db_engine, edition)
    config = settings(migrated_database)

    assert await call(db_engine, config, *edition.invite("--apply")) == EXIT_OK
    first = await queued(db_engine, edition.key)
    capsys.readouterr()
    assert await call(db_engine, config, *edition.invite("--apply")) == EXIT_OK
    again = capsys.readouterr().out

    invited = recipients(first)
    # Letter mentors are invited too (owner, 2026-12-20).
    assert {found["dormant"], found["lettered"]} <= set(invited)
    assert {found["applicant"], found["internal"]}.isdisjoint(invited)
    assert recipients(await queued(db_engine, edition.key)) == invited
    assert dict(line.split() for line in again.splitlines())["queued"] == "0"
    mine = next(r for r in first if r["payload"]["recipient_id"] == str(found["dormant"]))
    assert mine["payload"]["kind"] == INVITE_KIND
    assert mine["payload"]["wrap_path"] == PATH
    assert (mine["payload"]["wrap_mentors"], mine["payload"]["wrap_sessions"]) == ("1", "1")


async def refused(engine: AsyncEngine, edition: Edition, config: Settings, *extra: str) -> None:
    assert await call(engine, config, *edition.invite("--apply", *extra)) == EXIT_REFUSED
    assert await queued(engine, edition.key) == []


async def to_preview(engine: AsyncEngine, edition: Edition) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE wrap_editions SET status = 'preview' WHERE key = :k"), {"k": edition.key}
        )


async def test_the_email_switch_off_refuses(
    db_engine: AsyncEngine, migrated_database: str, edition: Edition
) -> None:
    await people(db_engine, edition)
    config = settings(migrated_database)
    flag = ("set-flag", "--edition", edition.key, "entry_email=off")
    assert await call(db_engine, config, *flag) == EXIT_OK

    await refused(db_engine, edition, config)


async def test_the_setting_off_refuses(
    db_engine: AsyncEngine, migrated_database: str, edition: Edition
) -> None:
    await people(db_engine, edition)

    await refused(db_engine, edition, settings(migrated_database, platform_wrap_enabled=False))


async def test_production_refuses_a_preview_even_when_asked(
    db_engine: AsyncEngine, migrated_database: str, edition: Edition
) -> None:
    await people(db_engine, edition)
    await to_preview(db_engine, edition)

    config = settings(migrated_database, environment="production")
    await refused(db_engine, edition, config, "--allow-preview")


async def test_apply_waits_for_the_template_but_a_dry_run_does_not(
    db_engine: AsyncEngine, migrated_database: str, edition: Edition
) -> None:
    """Queued before the template is mapped, the rows would wait uncounted and
    fill every sweep's batch; so nothing is queued until it is."""
    await people(db_engine, edition)
    config = settings(migrated_database, email_templates={})

    assert await call(db_engine, config, *edition.invite()) == EXIT_OK
    await refused(db_engine, edition, config)


async def test_a_preview_invites_outside_production_only_when_asked(
    db_engine: AsyncEngine, migrated_database: str, edition: Edition
) -> None:
    found = await people(db_engine, edition)
    await to_preview(db_engine, edition)
    config = settings(migrated_database, environment="staging")

    assert await call(db_engine, config, *edition.invite("--apply")) == EXIT_REFUSED
    assert await call(db_engine, config, *edition.invite("--apply", "--allow-preview")) == EXIT_OK
    assert found["dormant"] in recipients(await queued(db_engine, edition.key))


class Capture:
    def __init__(self) -> None:
        self.sent: list[tuple[str, Any]] = []

    def send(self, **kwargs: Any) -> None:
        self.sent.append((str(kwargs["notification"]), kwargs["context"]))


async def sent(
    engine: AsyncEngine,
    edition: Edition,
    config: Settings,
    monkeypatch: pytest.MonkeyPatch,
    *,
    kind: str = INVITE_KIND,
) -> list[tuple[str, Any]]:
    monkeypatch.setattr(wrap_email_state, "get_settings", lambda: config)
    async with engine.connect() as conn:
        edition_id = await conn.scalar(
            text("SELECT id FROM wrap_editions WHERE key = :k"), {"k": edition.key}
        )
    notifier = Capture()
    async with AsyncSession(engine) as session:
        await drain(
            session,
            notifier=notifier,
            now=dt.datetime.now(dt.UTC),
            settings=config,
            entity_id=edition_id,
            kind=kind,
        )
        await session.commit()
    return notifier.sent


async def test_a_queued_invitation_is_sent_with_its_link_and_figures(
    db_engine: AsyncEngine,
    migrated_database: str,
    edition: Edition,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found = await people(db_engine, edition)
    config = settings(migrated_database)
    assert await call(db_engine, config, *edition.invite("--apply")) == EXIT_OK

    out = await sent(db_engine, edition, config, monkeypatch)

    assert {name for name, _ in out} == {"wrap_platform_invite"}
    built = build_variables(["wrapUrl", "wrapSessions", "wrapMentors"], out[0][1])
    assert built["wrapUrl"].startswith(f"{APP}{PATH}?utm_")
    assert (built["wrapSessions"], built["wrapMentors"]) == ("1", "1")
    rows = await queued(db_engine, edition.key)
    mine = next(r for r in rows if r["payload"]["recipient_id"] == str(found["dormant"]))
    assert mine["status"] == "sent"


async def test_switching_the_email_off_skips_what_is_still_queued(
    db_engine: AsyncEngine,
    migrated_database: str,
    edition: Edition,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await people(db_engine, edition)
    config = settings(migrated_database)
    assert await call(db_engine, config, *edition.invite("--apply")) == EXIT_OK
    assert await call(
        db_engine, config, "set-flag", "--edition", edition.key, "entry_email=off"
    ) == (EXIT_OK)

    assert await sent(db_engine, edition, config, monkeypatch) == []
    assert {row["status"] for row in await queued(db_engine, edition.key)} == {"skipped"}


async def test_a_mentor_no_longer_approved_is_skipped(
    db_engine: AsyncEngine,
    migrated_database: str,
    edition: Edition,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found = await people(db_engine, edition)
    config = settings(migrated_database)
    assert await call(db_engine, config, *edition.invite("--apply")) == EXIT_OK
    async with db_engine.begin() as conn:
        await conn.execute(
            text("UPDATE mentor_profiles SET deleted_at = now() WHERE user_id = :u"),
            {"u": found["dormant"]},
        )

    await sent(db_engine, edition, config, monkeypatch)

    rows = await queued(db_engine, edition.key)
    mine = next(r for r in rows if r["payload"]["recipient_id"] == str(found["dormant"]))
    assert mine["status"] == "skipped"


async def test_an_unsubscribed_mentor_is_never_invited(
    db_engine: AsyncEngine,
    migrated_database: str,
    edition: Edition,
    capsys: pytest.CaptureFixture[str],
) -> None:
    found = await people(db_engine, edition)
    await unsubscribe(db_engine, found["dormant"])
    # A resubscribe is their latest choice, so they are emailed (decision 382).
    await unsubscribe(db_engine, found["lettered"], "resubscribed")
    capsys.readouterr()

    assert await call(db_engine, settings(migrated_database), *edition.invite("--apply")) == EXIT_OK

    out = dict(line.split() for line in capsys.readouterr().out.splitlines())
    invited = recipients(await queued(db_engine, edition.key))
    assert found["dormant"] not in invited
    assert found["lettered"] in invited
    assert int(out["unsubscribed"]) >= 1


async def test_a_mentor_who_unsubscribes_after_the_queue_is_skipped(
    db_engine: AsyncEngine,
    migrated_database: str,
    edition: Edition,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found = await people(db_engine, edition)
    config = settings(migrated_database)
    assert await call(db_engine, config, *edition.invite("--apply")) == EXIT_OK
    await unsubscribe(db_engine, found["dormant"])

    await sent(db_engine, edition, config, monkeypatch)

    rows = await queued(db_engine, edition.key)
    mine = next(r for r in rows if r["payload"]["recipient_id"] == str(found["dormant"]))
    theirs = next(r for r in rows if r["payload"]["recipient_id"] == str(found["lettered"]))
    assert (mine["status"], theirs["status"]) == ("skipped", "sent")


async def test_the_reminder_goes_once_to_the_same_mentors_apart_from_the_invite(
    db_engine: AsyncEngine,
    migrated_database: str,
    edition: Edition,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found = await people(db_engine, edition)
    config = settings(migrated_database)
    assert await call(db_engine, config, *edition.invite("--apply")) == EXIT_OK

    assert await call(db_engine, config, *edition.invite("--apply", "--reminder")) == EXIT_OK
    assert await call(db_engine, config, *edition.invite("--apply", "--reminder")) == EXIT_OK

    reminded = await queued(db_engine, edition.key, "wrap_platform_reminder")
    assert recipients(reminded) == recipients(await queued(db_engine, edition.key))
    assert {found["dormant"], found["lettered"]} <= set(recipients(reminded))
    assert {row["payload"]["kind"] for row in reminded} == {REMINDER_KIND}
    out = await sent(db_engine, edition, config, monkeypatch, kind=REMINDER_KIND)
    assert {name for name, _ in out} == {"wrap_platform_reminder"}


async def test_the_reminder_waits_for_its_own_template(
    db_engine: AsyncEngine, migrated_database: str, edition: Edition
) -> None:
    await people(db_engine, edition)
    config = settings(
        migrated_database, email_templates={"wrap_platform_invite": "emailit:tem_test"}
    )

    assert await call(db_engine, config, *edition.invite("--apply", "--reminder")) == EXIT_REFUSED
    assert await queued(db_engine, edition.key, "wrap_platform_reminder") == []
