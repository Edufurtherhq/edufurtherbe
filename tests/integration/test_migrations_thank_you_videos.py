"""What the `thank_you_video_invites` migration leaves behind (decision 372).

Split from `test_migrations.py` by area, as the file-size limit asks
(non-negotiable 11); the helpers are imported from there, not copied.
"""

import asyncpg
import pytest
from alembic import command
from tests.integration.helpers.migrations import ConfigFactory, MigrateTo, execute, scalar

pytestmark = pytest.mark.db

REVISION = "771592e20d5a"

MENTEE = "00000000-0000-7000-8000-000000000001"
MENTOR = "00000000-0000-7000-8000-000000000002"
OTHER_MENTEE = "00000000-0000-7000-8000-000000000003"
CAMPAIGN = "thank-you-2026"

SEED_TEMPLATE = """
INSERT INTO users (id, auth_id, email, primary_role, timezone) VALUES
  ('{mentee}', gen_random_uuid(), 'mentee@example.test', 'mentee', 'UTC'),
  ('{mentor}', gen_random_uuid(), 'mentor@example.test', 'mentor', 'UTC'),
  ('{other}', gen_random_uuid(), 'other@example.test', 'mentee', 'UTC');
"""
SEED = SEED_TEMPLATE.format(mentee=MENTEE, mentor=MENTOR, other=OTHER_MENTEE)
DELETE_USER = "DELETE FROM users WHERE id = '{}'"
INVITE = (
    "INSERT INTO thank_you_video_invites "
    "(campaign, mentee_id, mentor_id, token_hash, expires_at{extra}) VALUES "
    "('{campaign}', '{mentee}', '{mentor}', {digest}, now() + interval '30 days'{values})"
)
COUNT = "SELECT count(*) FROM thank_you_video_invites"


def invite(
    mentee: str = MENTEE,
    mentor: str = MENTOR,
    campaign: str = CAMPAIGN,
    seed: str = "a",
    extra: str = "",
    values: str = "",
    digest: str | None = None,
) -> str:
    """One invite row. ``seed`` makes a distinct 32-byte digest (or ``digest``
    gives the literal outright); ``extra`` and ``values`` add columns and their
    literals."""
    return INVITE.format(
        campaign=campaign,
        mentee=mentee,
        mentor=mentor,
        digest=digest or f"sha256('{seed}'::bytea)",
        extra=extra,
        values=values,
    )


def upgraded(url: str, migrate_to: MigrateTo) -> None:
    migrate_to(url, REVISION)
    execute(url, SEED)


def test_an_invite_starts_invited_with_its_defaults(
    disposable_database: str, migrate_to: MigrateTo
) -> None:
    upgraded(disposable_database, migrate_to)

    execute(disposable_database, invite())

    assert (
        scalar(
            disposable_database,
            "SELECT count(*) FROM thank_you_video_invites WHERE id IS NOT NULL "
            "AND status = 'invited' AND created_at IS NOT NULL AND updated_at IS NOT NULL",
        )
        == 1
    )


def test_one_invite_per_mentee_per_campaign(
    disposable_database: str, migrate_to: MigrateTo
) -> None:
    upgraded(disposable_database, migrate_to)
    execute(disposable_database, invite())

    with pytest.raises(asyncpg.UniqueViolationError):
        execute(disposable_database, invite(seed="b"))
    # The positive cases: another mentee, and the same mentee in another campaign.
    execute(disposable_database, invite(mentee=OTHER_MENTEE, seed="c"))
    execute(disposable_database, invite(campaign="thank-you-2027", seed="d"))
    assert scalar(disposable_database, COUNT) == 3


def test_a_token_digest_is_unique_and_exactly_32_bytes(
    disposable_database: str, migrate_to: MigrateTo
) -> None:
    upgraded(disposable_database, migrate_to)
    execute(disposable_database, invite())

    with pytest.raises(asyncpg.UniqueViolationError):
        execute(disposable_database, invite(mentee=OTHER_MENTEE, seed="a"))
    with pytest.raises(asyncpg.CheckViolationError):
        execute(disposable_database, invite(mentee=OTHER_MENTEE, digest="'\\x00'::bytea"))
    assert scalar(disposable_database, COUNT) == 1


def test_a_mentee_cannot_be_their_own_mentor(
    disposable_database: str, migrate_to: MigrateTo
) -> None:
    upgraded(disposable_database, migrate_to)

    with pytest.raises(asyncpg.CheckViolationError):
        execute(disposable_database, invite(mentee=MENTOR, mentor=MENTOR))
    assert scalar(disposable_database, COUNT) == 0


#: What each status needs beside it: past the invite, consent and a host; a
#: review, its time.
CLIP = ", consent_at, consent_version, video_provider", ", now(), 'v1', 'mux'"
REVIEWED = CLIP[0] + ", reviewed_at", CLIP[1] + ", now()"
STATUS_COLUMNS = {
    "invited": ("", ""),
    "uploaded": CLIP,
    "approved": REVIEWED,
    "rejected": REVIEWED,
    "withdrawn": ("", ""),
}


@pytest.mark.parametrize("status", list(STATUS_COLUMNS))
def test_every_status_is_allowed_with_what_it_needs(
    disposable_database: str, migrate_to: MigrateTo, status: str
) -> None:
    upgraded(disposable_database, migrate_to)
    extra, values = STATUS_COLUMNS[status]

    execute(
        disposable_database,
        invite(extra=f", status{extra}", values=f", '{status}'{values}"),
    )
    assert scalar(disposable_database, COUNT) == 1


@pytest.mark.parametrize("status", ["uploaded", "approved", "rejected"])
@pytest.mark.parametrize(
    ("extra", "values"),
    [
        (", video_provider, reviewed_at", ", 'mux', now()"),
        (", consent_at, consent_version, reviewed_at", ", now(), 'v1', now()"),
    ],
    ids=["no consent", "no host"],
)
def test_a_clip_past_the_invite_needs_consent_and_a_host(
    disposable_database: str, migrate_to: MigrateTo, status: str, extra: str, values: str
) -> None:
    upgraded(disposable_database, migrate_to)

    with pytest.raises(asyncpg.CheckViolationError):
        execute(
            disposable_database,
            invite(extra=f", status{extra}", values=f", '{status}'{values}"),
        )
    assert scalar(disposable_database, COUNT) == 0


@pytest.mark.parametrize("status", ["approved", "rejected"])
def test_a_review_needs_its_time(
    disposable_database: str, migrate_to: MigrateTo, status: str
) -> None:
    upgraded(disposable_database, migrate_to)

    with pytest.raises(asyncpg.CheckViolationError):
        execute(
            disposable_database,
            invite(extra=f", status{CLIP[0]}", values=f", '{status}'{CLIP[1]}"),
        )
    assert scalar(disposable_database, COUNT) == 0


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("status", "pending"),
        ("status", "Approved"),
        ("video_provider", "youtube"),
        ("campaign", ""),
        ("duration_seconds", "-1"),
    ],
)
def test_the_database_refuses_an_unknown_or_impossible_value(
    disposable_database: str, migrate_to: MigrateTo, column: str, value: str
) -> None:
    upgraded(disposable_database, migrate_to)

    if column == "campaign":
        statement = invite(campaign=value)
    else:
        literal = value if column == "duration_seconds" else f"'{value}'"
        statement = invite(extra=f", {column}", values=f", {literal}")
    with pytest.raises(asyncpg.CheckViolationError):
        execute(disposable_database, statement)
    assert scalar(disposable_database, COUNT) == 0


def test_a_clip_id_needs_its_provider(disposable_database: str, migrate_to: MigrateTo) -> None:
    upgraded(disposable_database, migrate_to)

    with pytest.raises(asyncpg.CheckViolationError):
        execute(disposable_database, invite(extra=", video_asset_id", values=", 'asset-1'"))
    # The positive case: the same id with the host named.
    execute(
        disposable_database,
        invite(
            extra=", video_provider, video_upload_id, video_asset_id, video_playback_id",
            values=", 'mux', 'up-1', 'asset-1', 'play-1'",
        ),
    )
    assert scalar(disposable_database, COUNT) == 1


def test_consent_comes_with_its_wording(disposable_database: str, migrate_to: MigrateTo) -> None:
    upgraded(disposable_database, migrate_to)

    with pytest.raises(asyncpg.CheckViolationError):
        execute(disposable_database, invite(extra=", consent_at", values=", now()"))
    with pytest.raises(asyncpg.CheckViolationError):
        execute(disposable_database, invite(extra=", consent_version", values=", 'v1'"))
    execute(
        disposable_database,
        invite(extra=", consent_at, consent_version", values=", now(), 'v1'"),
    )
    assert scalar(disposable_database, COUNT) == 1


@pytest.mark.parametrize("who", [MENTEE, MENTOR])
def test_deleting_either_person_deletes_the_invite(
    disposable_database: str, migrate_to: MigrateTo, who: str
) -> None:
    upgraded(disposable_database, migrate_to)
    execute(disposable_database, invite())
    execute(disposable_database, invite(mentee=OTHER_MENTEE, seed="b"))

    execute(disposable_database, DELETE_USER.format(who))

    remaining = 1 if who == MENTEE else 0
    assert scalar(disposable_database, COUNT) == remaining


def test_deleting_the_reviewer_keeps_the_review(
    disposable_database: str, migrate_to: MigrateTo
) -> None:
    upgraded(disposable_database, migrate_to)
    execute(
        disposable_database,
        invite(
            mentee=OTHER_MENTEE,
            extra=f", status, reviewed_by{REVIEWED[0]}",
            values=f", 'approved', '{MENTEE}'{REVIEWED[1]}",
        ),
    )

    execute(disposable_database, DELETE_USER.format(MENTEE))

    assert (
        scalar(
            disposable_database,
            "SELECT count(*) FROM thank_you_video_invites "
            "WHERE reviewed_by IS NULL AND reviewed_at IS NOT NULL AND status = 'approved'",
        )
        == 1
    )


def test_an_existing_invite_reads_as_never_reminded_by_an_admin(
    disposable_database: str, make_alembic_config: ConfigFactory, migrate_to: MigrateTo
) -> None:
    """Upgraded with a row in place: it reads as never reminded, and the
    downgrade drops only the column."""
    config = make_alembic_config(disposable_database)
    migrate_to(disposable_database, "5e3b9c1d7a24")
    execute(disposable_database, SEED)
    execute(disposable_database, invite())

    command.upgrade(config, "8c2d4f6a1b93")
    never = "SELECT count(*) FROM thank_you_video_invites WHERE reminded_at IS NULL"
    assert scalar(disposable_database, never) == 1
    execute(disposable_database, "UPDATE thank_you_video_invites SET reminded_at = now()")
    assert scalar(disposable_database, never) == 0

    command.downgrade(config, "5e3b9c1d7a24")
    assert scalar(disposable_database, COUNT) == 1


def test_an_existing_invite_reads_as_no_upload_refused(
    disposable_database: str, make_alembic_config: ConfigFactory, migrate_to: MigrateTo
) -> None:
    """Upgraded with a row in place: nothing refused, only a known reason is
    stored, and the downgrade drops only the column."""
    config = make_alembic_config(disposable_database)
    migrate_to(disposable_database, "8c2d4f6a1b93")
    execute(disposable_database, SEED)
    execute(disposable_database, invite())

    command.upgrade(config, "b4e7a2c91d05")
    none = "SELECT count(*) FROM thank_you_video_invites WHERE upload_refusal IS NULL"
    assert scalar(disposable_database, none) == 1
    with pytest.raises(asyncpg.CheckViolationError):
        execute(disposable_database, "UPDATE thank_you_video_invites SET upload_refusal = 'big'")
    set_refusal = "UPDATE thank_you_video_invites SET upload_refusal = "
    execute(disposable_database, set_refusal + "'too_long'")
    execute(disposable_database, set_refusal + "'failed'")
    assert scalar(disposable_database, none) == 0

    command.downgrade(config, "8c2d4f6a1b93")
    assert scalar(disposable_database, COUNT) == 1
