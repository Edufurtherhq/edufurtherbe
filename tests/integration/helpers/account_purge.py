"""What `test_account_purge.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from tests.emailit_fakes import FakeAudiences
from tests.integration.thank_you_fakes import Mux, mux_host

from app.infra.auth.admin import AdminApiError
from app.infra.clients.loops_contacts import ContactsError
from app.infra.db.account_purge import purge_due_accounts
from conftest import WRAP_ROWS, add_user, add_wrap_edition

DAY = dt.timedelta(days=1)


AVATAR = "https://project.supabase.co/storage/v1/object/public/profile-images/users/x/avatar-1.png"


class FakeAdmin:
    def __init__(self, *, fail: bool = False) -> None:
        self.deleted: list[UUID] = []
        self.fail = fail

    def delete_user(self, auth_id: UUID) -> None:
        if self.fail:
            raise AdminApiError("delete user failed with 500")
        self.deleted.append(auth_id)


class FakeContacts:
    def __init__(self, *, fail: bool = False) -> None:
        self.deleted: list[str] = []
        self.fail = fail

    def delete(self, email: str) -> None:
        if self.fail:
            raise ContactsError("loops contact delete failed with 500")
        self.deleted.append(email)


class FakeStorage:
    def __init__(self) -> None:
        self.dropped: list[str] = []

    def drop_url(self, url: str) -> bool:
        self.dropped.append(url)
        return True


async def one(engine: AsyncEngine, sql: str, **params: Any) -> Any:
    async with engine.connect() as conn:
        return (await conn.execute(text(sql), params)).mappings().one()


async def count(engine: AsyncEngine, table: str, column: str, user: UUID) -> int:
    row = await one(engine, f"SELECT count(*) AS n FROM {table} WHERE {column} = :u", u=user)  # noqa: S608
    return int(row["n"])


async def deleted(engine: AsyncEngine, user: UUID, *, purge_in: dt.timedelta) -> None:
    """Mark ``user`` deleted, with the purge date ``purge_in`` from now."""
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE users SET deleted_at = now() - interval '31 days', "
                "deletion_purge_at = now() + :purge_in WHERE id = :u"
            ),
            {"u": user, "purge_in": purge_in},
        )


async def a_full_account(engine: AsyncEngine, tag: str) -> tuple[UUID, UUID]:
    """A mentee with something in every table the purge clears."""
    auth = uuid4()
    async with engine.begin() as conn:
        user = await add_user(
            conn,
            f"purge-{tag}@example.test",
            auth_id=auth,
            slug=f"purge-{tag}",
            first_name="Ada",
            last_name="Obi",
            primary_role="mentee",
        )
        statements = [
            "INSERT INTO user_profiles (user_id, avatar_url, about_me) "
            "VALUES (:u, :a, 'About Ada')",
            "INSERT INTO user_languages (user_id, language_id) "
            "SELECT :u, id FROM languages ORDER BY id LIMIT 1",
            "INSERT INTO education_entries (user_id, school_name_raw) VALUES (:u, 'Unilag')",
            "INSERT INTO user_awards (user_id, institution, title) "
            "VALUES (:u, 'Chevening', 'Scholar')",
            "INSERT INTO mentee_goals (user_id, notes) VALUES (:u, 'Study in Canada')",
            "INSERT INTO mentee_goal_schools (goal_id, school_name_raw, position) "
            "SELECT id, 'UofT', 0 FROM mentee_goals WHERE user_id = :u",
            "INSERT INTO calendar_connections (user_id, provider, refresh_token_encrypted) "
            "VALUES (:u, 'google', 'secret')",
            "INSERT INTO auth_identities (user_id, provider, provider_user_id) "
            "VALUES (:u, 'google', :a)",
            "INSERT INTO feature_interest (user_id, feature) VALUES (:u, 'messaging')",
            "INSERT INTO user_links (user_id, kind, platform, url) "
            "VALUES (:u, 'social', 'x', 'https://x.com/ada')",
            "INSERT INTO user_onboarding (user_id) VALUES (:u)",
            "INSERT INTO user_activity_days (user_id, day) VALUES (:u, current_date)",
            "INSERT INTO user_dismissed_notices (user_id, notice_key) "
            "VALUES (:u, 'whats-new:2026-11-migration')",
            "INSERT INTO mentor_profile_visits (mentor_user_id, day, visitor_key, signed_in) "
            "VALUES (:u, current_date, decode(repeat('ab', 32), 'hex'), false)",
            "INSERT INTO mentor_profile_shares "
            "(mentor_user_id, day, visitor_key, signed_in, method, own) "
            "VALUES (:u, current_date, decode(repeat('ab', 32), 'hex'), true, 'copy', true)",
            "INSERT INTO legal_documents (type, version, content_url, effective_from) "
            "VALUES ('terms_of_service', :a, 'https://example.com/terms', now())",
            "INSERT INTO user_legal_consents (user_id, legal_document_id, ip_address) "
            "SELECT :u, id, '203.0.113.7' FROM legal_documents WHERE version = :a",
        ]
        for statement in statements:
            await conn.execute(
                text(statement),
                {"u": user, "a": AVATAR if "avatar_url" in statement else str(user)},
            )
        # A form they sent from the public site, by address (PRD 36).
        await conn.execute(
            text(
                "INSERT INTO site_requests (kind, payload, contact_email) "
                "VALUES ('partner', '{}', :email)"
            ),
            {"email": f"purge-{tag}@example.test"},
        )
        # Their last marketing email choice, by address (decision 382).
        await conn.execute(text(CHOICE), {"email": f"purge-{tag}@example.test"})
        # Their year-end letter, as if they mentored too (decision 379).
        edition = await add_wrap_edition(conn)
        for statement in WRAP_ROWS.values():
            await conn.execute(text(statement), {"edition": edition, "mentor": user})
        # Their own mentor, so no other test's account is named (decision 372).
        mentor = await add_user(conn, f"purge-mentor-{tag}@example.test", primary_role="mentor")
        await conn.execute(text(INVITE), {"mentee": user, "mentor": mentor, "seed": str(user)})
    return user, auth


#: A marketing email choice, held by the hash of the address (decision 382).
CHOICE = (
    "INSERT INTO marketing_choices (address_hash, choice, chosen_at) "
    "VALUES (sha256(convert_to(:email, 'UTF8')), 'unsubscribed', now())"
)


#: A thank-you video invite between two people (decision 372).
INVITE = (
    "INSERT INTO thank_you_video_invites (campaign, mentee_id, mentor_id, token_hash, expires_at) "
    "VALUES ('thank-you-2026', :mentee, :mentor, sha256(convert_to(:seed, 'UTF8')), "
    "now() + interval '30 days')"
)


def factory(engine: AsyncEngine) -> async_sessionmaker[Any]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def purge(
    engine: AsyncEngine,
    admin: FakeAdmin,
    storage: FakeStorage,
    contacts: FakeContacts | None = None,
    audiences: FakeAudiences | None = None,
    mux: Mux | None = None,
    **kw: Any,
) -> Any:
    return await purge_due_accounts(
        factory(engine),
        admin=admin,
        contacts=contacts or FakeContacts(),
        audiences=audiences or FakeAudiences(),
        video_host=mux_host(mux or Mux()),
        storage=storage,
        now=dt.datetime.now(dt.UTC),
        **kw,
    )
