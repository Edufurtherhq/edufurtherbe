"""The letter's "your letter is ready" email, from the ops command to the send
(decision 379).

Each test drives a letter edition over March 2019 (`letter_fixture`) as the
team will: words loaded for three mentors who held a session there, one then
excluded and one whose stored words stop filling, plus one with no words.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from pydantic import SecretStr
from scripts import wrap_edition as script
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from tests.integration.helpers.wrap_edition_script import (  # noqa: F401 - letter_fixture is a fixture
    APP,
    NOW,
    content_file,
    held_in_march,
    letter_fixture,
    load,
)
from tests.integration.helpers.wrap_invites import unsubscribe

from app.core.config import Settings
from app.domain.messages import build_variables
from app.infra.db import wrap_email_state
from app.infra.db.outbox import drain
from app.infra.db.wrap_email_state import LETTER_READY_KIND
from app.infra.etl.cli import EXIT_OK, EXIT_REFUSED

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

PATH = "/dashboard?wrap=2026"


def settings(migrated_database: str, **values: Any) -> Settings:
    base = Settings(
        _env_file=None,
        database_url=SecretStr(migrated_database),
        app_base_url=APP,
        mentor_wrap_enabled=True,
        email_templates={"wrap_letter_ready": "emailit:tem_test"},
    )
    return base.model_copy(update=values)


async def call(engine: AsyncEngine, config: Settings, *argv: str) -> int:
    return await script.run(
        engine, script.parser().parse_args(argv), now=NOW, app_base_url=APP, settings=config
    )


@pytest_asyncio.fixture
async def edition(
    db_engine: AsyncEngine, migrated_database: str, letter: str
) -> AsyncIterator[str]:
    """``letter`` live with its email on; what it queued deleted after."""
    config = settings(migrated_database)
    for step in (
        ("status", "--edition", letter, "--to", "preview"),
        ("status", "--edition", letter, "--to", "live"),
        ("set-flag", "--edition", letter, "entry_email=on"),
    ):
        assert await call(db_engine, config, *step) == EXIT_OK
    yield letter
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "DELETE FROM outbox_events WHERE entity_id = "
                "(SELECT id FROM wrap_editions WHERE key = :k)"
            ),
            {"k": letter},
        )


def send(key: str, *extra: str) -> tuple[str, ...]:
    return ("invite", "--edition", key, "--path", PATH, *extra)


async def break_words(engine: AsyncEngine, mentor: uuid.UUID) -> None:
    """Words loaded before the top percent was retired still name it."""
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE mentor_wrap_content SET content = jsonb_set(content, '{letter,1}', "
                "'\"Top {top_pct}%.\"') WHERE mentor_id = :m"
            ),
            {"m": mentor},
        )


async def exclude(engine: AsyncEngine, config: Settings, key: str, mentor: uuid.UUID) -> None:
    excluded = ("override", "--edition", key, "--mentor", str(mentor), "--exclude")
    assert await call(engine, config, *excluded) == EXIT_OK


async def delete_account(engine: AsyncEngine, mentor: uuid.UUID) -> None:
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE users SET deleted_at = now() WHERE id = :u"), {"u": mentor})


WORDED = ("reader", "out", "broken", "gone")


async def people(
    engine: AsyncEngine, config: Settings, key: str, tmp_path: Any
) -> dict[str, uuid.UUID]:
    """A reader, an excluded mentor, one whose words no longer fill, one who
    has since deleted their account (no longer a letter mentor), and one the
    file has no words for; all five held a session in the window."""
    found = {name: (await held_in_march(engine))[0] for name in (*WORDED, "wordless")}
    raw = content_file(key, found["reader"])
    raw["mentors"] = [{"mentor_id": str(found[name])} for name in WORDED]
    assert await load(engine, tmp_path, key, raw) == EXIT_OK
    await exclude(engine, config, key, found["out"])
    await break_words(engine, found["broken"])
    await delete_account(engine, found["gone"])
    return found


async def queued(engine: AsyncEngine, key: str) -> list[dict[str, Any]]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT o.payload, o.status, o.attempts FROM outbox_events o "
                "JOIN wrap_editions e ON e.id = o.entity_id "
                "WHERE e.key = :k AND o.event_type = 'wrap_letter_ready'"
            ),
            {"k": key},
        )
        return [dict(row) for row in rows.mappings().all()]


def recipients(rows: list[dict[str, Any]]) -> list[uuid.UUID]:
    return sorted(uuid.UUID(row["payload"]["recipient_id"]) for row in rows)


def counts(out: str) -> dict[str, int]:
    return {name: int(value) for name, value in (line.split() for line in out.splitlines())}


async def test_a_dry_run_counts_who_cannot_be_sent_and_queues_nothing(
    db_engine: AsyncEngine,
    migrated_database: str,
    edition: str,
    tmp_path: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = settings(migrated_database)
    await people(db_engine, config, edition, tmp_path)
    capsys.readouterr()

    assert await call(db_engine, config, *send(edition)) == EXIT_OK

    out = capsys.readouterr().out
    found = counts(out)
    assert (found["excluded"], found["cannot_fill"]) == (1, 1)
    assert (found["readers"], found["would_queue"]) == (1, 1)
    assert found["without_words"] >= 1
    # The reader, excluded, broken and wordless mentors; the deleted one is gone.
    assert found["letter_mentors"] >= len(WORDED)
    assert "@" not in out
    assert await queued(db_engine, edition) == []


async def test_apply_tells_each_reader_once(
    db_engine: AsyncEngine,
    migrated_database: str,
    edition: str,
    tmp_path: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = settings(migrated_database)
    found = await people(db_engine, config, edition, tmp_path)

    assert await call(db_engine, config, *send(edition, "--apply")) == EXIT_OK
    first = await queued(db_engine, edition)
    capsys.readouterr()
    assert await call(db_engine, config, *send(edition, "--apply")) == EXIT_OK
    again = counts(capsys.readouterr().out)

    assert recipients(first) == [found["reader"]]
    assert recipients(await queued(db_engine, edition)) == [found["reader"]]
    assert (again["already_queued"], again["queued"]) == (1, 0)
    assert first[0]["payload"]["kind"] == LETTER_READY_KIND
    assert first[0]["payload"]["wrap_path"] == PATH


async def refused(engine: AsyncEngine, key: str, config: Settings, *extra: str) -> None:
    assert await call(engine, config, *send(key, "--apply", *extra)) == EXIT_REFUSED
    assert await queued(engine, key) == []


async def to_preview(engine: AsyncEngine, key: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE wrap_editions SET status = 'preview' WHERE key = :k"), {"k": key}
        )


async def test_the_email_switch_off_refuses(
    db_engine: AsyncEngine, migrated_database: str, edition: str, tmp_path: Any
) -> None:
    config = settings(migrated_database)
    await people(db_engine, config, edition, tmp_path)
    flag = ("set-flag", "--edition", edition, "entry_email=off")
    assert await call(db_engine, config, *flag) == EXIT_OK

    await refused(db_engine, edition, config)


async def test_the_mentor_wrap_setting_off_refuses(
    db_engine: AsyncEngine, migrated_database: str, edition: str, tmp_path: Any
) -> None:
    config = settings(migrated_database)
    await people(db_engine, config, edition, tmp_path)

    off = settings(migrated_database, mentor_wrap_enabled=False, platform_wrap_enabled=True)
    await refused(db_engine, edition, off)


async def test_production_refuses_a_preview_even_when_asked(
    db_engine: AsyncEngine, migrated_database: str, edition: str, tmp_path: Any
) -> None:
    await people(db_engine, settings(migrated_database), edition, tmp_path)
    await to_preview(db_engine, edition)

    config = settings(migrated_database, environment="production")
    await refused(db_engine, edition, config, "--allow-preview")


async def test_apply_waits_for_the_template_but_a_dry_run_does_not(
    db_engine: AsyncEngine, migrated_database: str, edition: str, tmp_path: Any
) -> None:
    await people(db_engine, settings(migrated_database), edition, tmp_path)
    # The Platform wrap's template mapped is not this email's.
    config = settings(
        migrated_database, email_templates={"wrap_platform_invite": "emailit:tem_other"}
    )

    assert await call(db_engine, config, *send(edition)) == EXIT_OK
    await refused(db_engine, edition, config)


async def test_a_preview_sends_outside_production_only_when_asked(
    db_engine: AsyncEngine, migrated_database: str, edition: str, tmp_path: Any
) -> None:
    config = settings(migrated_database, environment="staging")
    found = await people(db_engine, config, edition, tmp_path)
    await to_preview(db_engine, edition)

    assert await call(db_engine, config, *send(edition, "--apply")) == EXIT_REFUSED
    assert await call(db_engine, config, *send(edition, "--apply", "--allow-preview")) == EXIT_OK
    assert recipients(await queued(db_engine, edition)) == [found["reader"]]


class Capture:
    def __init__(self) -> None:
        self.sent: list[tuple[str, Any]] = []

    def send(self, **kwargs: Any) -> None:
        self.sent.append((str(kwargs["notification"]), kwargs["context"]))


async def sent(
    engine: AsyncEngine, key: str, config: Settings, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[str, Any]]:
    monkeypatch.setattr(wrap_email_state, "get_settings", lambda: config)
    async with engine.connect() as conn:
        edition_id = await conn.scalar(
            text("SELECT id FROM wrap_editions WHERE key = :k"), {"k": key}
        )
    notifier = Capture()
    async with AsyncSession(engine) as session:
        await drain(
            session,
            notifier=notifier,
            now=dt.datetime.now(dt.UTC),
            settings=config,
            entity_id=edition_id,
            kind=LETTER_READY_KIND,
        )
        await session.commit()
    return notifier.sent


async def test_a_queued_email_is_sent_with_the_letter_link(
    db_engine: AsyncEngine,
    migrated_database: str,
    edition: str,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = settings(migrated_database)
    await people(db_engine, config, edition, tmp_path)
    assert await call(db_engine, config, *send(edition, "--apply")) == EXIT_OK

    out = await sent(db_engine, edition, config, monkeypatch)

    assert [name for name, _ in out] == ["wrap_letter_ready"]
    built = build_variables(["letterUrl", "recipientFirstName"], out[0][1])
    assert built["letterUrl"].startswith(f"{APP}{PATH}&utm_")
    assert built["recipientFirstName"] == "Goodness"
    assert [row["status"] for row in await queued(db_engine, edition)] == ["sent"]


async def skipped_after(
    engine: AsyncEngine,
    config: Settings,
    key: str,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    change: Any,
) -> None:
    """Queue the reader's email, apply ``change`` to them, then drain: the
    row is skipped for good and nothing goes out."""
    found = await people(engine, config, key, tmp_path)
    assert await call(engine, config, *send(key, "--apply")) == EXIT_OK
    await change(found["reader"])

    assert await sent(engine, key, config, monkeypatch) == []
    assert [row["status"] for row in await queued(engine, key)] == ["skipped"]


async def test_a_reader_excluded_after_queueing_is_skipped(
    db_engine: AsyncEngine,
    migrated_database: str,
    edition: str,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = settings(migrated_database)

    async def change(mentor: uuid.UUID) -> None:
        await exclude(db_engine, config, edition, mentor)

    await skipped_after(db_engine, config, edition, tmp_path, monkeypatch, change)


async def test_words_that_stop_filling_wait_until_the_file_is_fixed(
    db_engine: AsyncEngine,
    migrated_database: str,
    edition: str,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Skipped for good, the row would block that mentor's email even after
    the team reloads words that fill; so it waits, uncounted, and goes then."""
    config = settings(migrated_database)
    found = await people(db_engine, config, edition, tmp_path)
    assert await call(db_engine, config, *send(edition, "--apply")) == EXIT_OK
    await break_words(db_engine, found["reader"])

    assert await sent(db_engine, edition, config, monkeypatch) == []
    rows = await queued(db_engine, edition)
    assert [(row["status"], row["attempts"]) for row in rows] == [("pending", 0)]

    raw = content_file(edition, found["reader"])
    raw["mentors"] = [{"mentor_id": str(found[name])} for name in ("reader", "out", "broken")]
    assert await load(db_engine, tmp_path, edition, raw) == EXIT_OK

    assert [name for name, _ in await sent(db_engine, edition, config, monkeypatch)] == [
        "wrap_letter_ready"
    ]
    assert [row["status"] for row in await queued(db_engine, edition)] == ["sent"]


async def test_switching_the_email_off_skips_what_is_still_queued(
    db_engine: AsyncEngine,
    migrated_database: str,
    edition: str,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = settings(migrated_database)

    async def change(_: uuid.UUID) -> None:
        flag = ("set-flag", "--edition", edition, "entry_email=off")
        assert await call(db_engine, config, *flag) == EXIT_OK

    await skipped_after(db_engine, config, edition, tmp_path, monkeypatch, change)


async def test_a_reader_who_deleted_their_account_is_skipped(
    db_engine: AsyncEngine,
    migrated_database: str,
    edition: str,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def change(mentor: uuid.UUID) -> None:
        await delete_account(db_engine, mentor)

    config = settings(migrated_database)
    await skipped_after(db_engine, config, edition, tmp_path, monkeypatch, change)


async def test_report_shows_how_far_each_mentor_got_and_their_email(
    db_engine: AsyncEngine,
    migrated_database: str,
    edition: str,
    tmp_path: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = settings(migrated_database)
    found = await people(db_engine, config, edition, tmp_path)
    assert await call(db_engine, config, *send(edition, "--apply")) == EXIT_OK
    opened, goals, sealed = (NOW + dt.timedelta(minutes=m) for m in (1, 5, 6))
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO mentor_wrap_state (edition_id, mentor_id, first_opened_at, "
                "last_scene_key, goals, goals_set_at, sealed_at) SELECT id, :m, :o, 'goals', "
                "'{\"mentees\": 3}', :g, :s FROM wrap_editions WHERE key = :k"
            ),
            {"m": found["reader"], "o": opened, "g": goals, "s": sealed, "k": edition},
        )
    capsys.readouterr()

    assert await call(db_engine, config, "report", "--edition", edition) == EXIT_OK

    lines = capsys.readouterr().out.splitlines()
    header = lines[0].split(",")
    tracked = ["first_opened_at", "last_scene_key", "goals_set_at", "sealed_at", "letter_email"]
    assert header[-6:] == [*tracked, "cannot_fill"]
    rows = {line.split(",")[0]: line.split(",") for line in lines[1:]}
    assert rows[str(found["reader"])][-6:-1] == [
        opened.isoformat(), "goals", goals.isoformat(), sealed.isoformat(), "pending",
    ]  # fmt: skip
    # Never opened and never emailed: blank, not a guess.
    assert rows[str(found["wordless"])][-6:-1] == ["", "", "", "", ""]


async def test_an_unsubscribed_reader_is_not_told(
    db_engine: AsyncEngine,
    migrated_database: str,
    edition: str,
    tmp_path: Any,
) -> None:
    config = settings(migrated_database)
    found = await people(db_engine, config, edition, tmp_path)
    await unsubscribe(db_engine, found["reader"])

    assert await call(db_engine, config, *send(edition, "--apply")) == EXIT_OK

    assert await queued(db_engine, edition) == []


async def test_a_reader_who_unsubscribes_after_the_queue_is_skipped(
    db_engine: AsyncEngine,
    migrated_database: str,
    edition: str,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def change(mentor: uuid.UUID) -> None:
        await unsubscribe(db_engine, mentor)

    config = settings(migrated_database)
    await skipped_after(db_engine, config, edition, tmp_path, monkeypatch, change)
