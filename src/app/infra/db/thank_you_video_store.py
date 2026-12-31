"""Thank-you video invites as their link and the video host see them (decision 372).

**One statement of which invite a link opens**, `_open_invite`: the token's
digest, not expired on the database's clock, not closed (`CLOSED_STATUSES`),
and both people still live. The page's read and the upload's write both
compose it, so a link that reads as gone can never be written through.

**The upload's write is conditional**, not a lock held across the host's
call: the URL is made first, then one `UPDATE` stores it only while the invite
is still open and still `invited`. Two requests at once both store an upload
id, the later one winning, which is the overwrite an unfinished upload allows;
neither can write past a clip the webhook already recorded.

**The webhook locks the invite an asset's label names** (`FOR UPDATE`, by
primary key), so two deliveries about it decide one after the other and the
second finds the clip recorded (`ClipAction.ALREADY_RECORDED`).

**Marketing's review writes are conditional too** (decision 372): a verdict
is stored only while the clip is reviewable, in the `UPDATE` itself, so a
review that loses a race to a withdrawal writes nothing. The account
purge locks the invite rows (`FOR UPDATE`) before the host deletes the clip, and
holds them through its write, so a webhook recording a clip waits and then finds
the invite gone, and deletes that clip itself. A withdrawal locks only while it
decides and writes (`withdrawn_thank_you_video`).

**An admin's reminder claims one invite at a time** (`claim_reminder`): it
locks the row, reads the 24-hour rule and stamps it, and the caller commits
before the marketing provider is called. A second admin's claim waits on the
lock, reads the first one's stamp and is refused, so a mentee is reminded
once however many admins press at once; one row per transaction cannot
deadlock. A reminder that surely did not go out puts the earlier stamp back
(`unstamp`), only if nobody has stamped since.

No admin read selects the token's digest or the upload and asset ids.

**The approved tag follows the status** (`follow_approval`): the review,
the withdrawal and the purge queue it in the transaction that changes it.

Nothing here commits; the caller does.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import and_, case, func, not_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.domain.enums import ThankYouInviteStatus, UploadRefusal, VideoProvider
from app.domain.thank_you_reminders import RemindSkip, last_reminded_at, remind_skip
from app.domain.thank_you_videos import (
    APPROVED_TAG,
    CLOSED_STATUSES,
    REVIEWABLE_STATUSES,
    approved_tag_removal,
)
from app.infra.db.models.thank_you_videos import ThankYouVideoInvite
from app.infra.db.models.user import User
from app.infra.db.outbox import THANK_YOU_INVITE, enqueue_tag
from app.infra.db.predicates import erased, live

__all__ = [
    "Claimed",
    "ClipState",
    "OpenInvite",
    "admin_invite",
    "approved_with_mentor",
    "claim_reminder",
    "find_open_invite",
    "follow_approval",
    "list_invites",
    "lock_clip_assets",
    "lock_clip_state",
    "lock_for_withdrawal",
    "note_asset",
    "playable",
    "record_clip",
    "refuse_clip",
    "review",
    "start_upload",
    "unstamp",
    "withdraw",
]

_MENTEE = aliased(User, name="mentee")
_MENTOR = aliased(User, name="mentor")


@dataclass(frozen=True, slots=True)
class OpenInvite:
    """An invite its link still opens, as the page shows it."""

    id: UUID
    status: ThankYouInviteStatus
    mentee_first_name: str | None
    mentor_first_name: str | None
    mentor_slug: str | None
    expires_at: dt.datetime
    upload_refusal: UploadRefusal | None


@dataclass(frozen=True, slots=True)
class ClipState:
    """What an asset's invite holds, the mentee to tag (``None``: no live
    mentee), and whether both people are live (`_both_live`), which a
    reviewer-facing step needs."""

    invite_id: UUID
    status: ThankYouInviteStatus
    video_upload_id: str | None
    video_asset_id: str | None
    mentee_id: UUID | None
    both_live: bool


def _open_invite(digest: bytes) -> list[Any]:
    """The one rule for which invite a link's digest opens."""
    invite = ThankYouVideoInvite
    return [
        invite.token_hash == digest,
        invite.expires_at > func.now(),
        invite.status.not_in([str(s) for s in CLOSED_STATUSES]),
        _MENTEE.id == invite.mentee_id,
        _MENTOR.id == invite.mentor_id,
        live(_MENTEE),
        live(_MENTOR),
    ]


async def find_open_invite(session: AsyncSession, digest: bytes) -> OpenInvite | None:
    """The invite ``digest`` opens, or ``None`` for any link that opens nothing."""
    invite = ThankYouVideoInvite
    row = (
        await session.execute(
            select(
                invite.id,
                invite.status,
                _MENTEE.first_name,
                _MENTOR.first_name,
                _MENTOR.slug,
                invite.expires_at,
                invite.upload_refusal,
            ).where(*_open_invite(digest))
        )
    ).one_or_none()
    if row is None:
        return None
    return OpenInvite(
        id=row[0],
        status=row[1],
        mentee_first_name=row[2],
        mentor_first_name=row[3],
        mentor_slug=row[4],
        expires_at=row[5],
        upload_refusal=row[6],
    )


async def start_upload(
    session: AsyncSession,
    digest: bytes,
    *,
    consent_version: str,
    video_provider: VideoProvider,
    video_upload_id: str,
) -> bool:
    """Store a new upload on the invite ``digest`` opens, while it is still
    ``invited``; whether it was stored.

    The first consent stands: its time and its wording's version are kept
    together, so they always describe one agreement. An earlier upload id is
    replaced, since that upload never finished (the status says so), and so is
    any asset it noted: that asset's clip will be deleted when it arrives. An
    earlier upload's refusal is cleared: this one has not been judged.
    """
    invite = ThankYouVideoInvite
    first = invite.consent_at.is_(None)
    stored = await session.execute(
        update(invite)
        .where(*_open_invite(digest), invite.status == ThankYouInviteStatus.INVITED)
        .values(
            consent_at=func.coalesce(invite.consent_at, func.now()),
            consent_version=case((first, consent_version), else_=invite.consent_version),
            video_provider=video_provider,
            video_upload_id=video_upload_id,
            video_asset_id=None,
            upload_refusal=None,
        )
        .returning(invite.id)
    )
    return stored.scalar_one_or_none() is not None


async def lock_clip_state(session: AsyncSession, invite_id: UUID) -> ClipState | None:
    """The invite an asset's label names, locked until the caller commits, so
    two deliveries about it decide one after the other; ``None`` if it is gone."""
    invite = ThankYouVideoInvite
    row = (
        await session.execute(
            select(
                invite.status,
                invite.video_upload_id,
                invite.video_asset_id,
                invite.mentee_id,
                live(_MENTEE),
                _both_live(),
            )
            .join(_MENTEE, _MENTEE.id == invite.mentee_id)
            .where(invite.id == invite_id)
            .with_for_update(of=invite)
        )
    ).one_or_none()
    if row is None:
        return None
    status, upload_id, asset_id, mentee_id, mentee_live, both_live = row
    return ClipState(
        invite_id=invite_id,
        status=status,
        video_upload_id=upload_id,
        video_asset_id=asset_id,
        mentee_id=mentee_id if mentee_live else None,
        both_live=both_live,
    )


async def note_asset(session: AsyncSession, invite_id: UUID, video_asset_id: str) -> None:
    """The asset the current upload became, before it is ready, so a clip
    that never gets ready can still be found and deleted."""
    invite = ThankYouVideoInvite
    await session.execute(
        update(invite).where(invite.id == invite_id).values(video_asset_id=video_asset_id)
    )


async def refuse_clip(session: AsyncSession, invite_id: UUID, reason: UploadRefusal) -> None:
    """The current upload's clip is refused (the caller deletes it at the
    host): its asset id dropped, whether or not it was noted, and ``reason``
    kept for the page. The invite stays ``invited``, so the mentee may upload
    again."""
    invite = ThankYouVideoInvite
    await session.execute(
        update(invite)
        .where(invite.id == invite_id)
        .values(video_asset_id=None, upload_refusal=reason)
    )


async def record_clip(
    session: AsyncSession,
    invite_id: UUID,
    *,
    video_asset_id: str,
    video_playback_id: str,
    duration_seconds: int | None,
) -> None:
    """The invite's clip is in: its ids stored, the invite ``uploaded``, and
    an earlier clip's refusal (another asset of the same upload) cleared."""
    invite = ThankYouVideoInvite
    await session.execute(
        update(invite)
        .where(invite.id == invite_id)
        .values(
            status=ThankYouInviteStatus.UPLOADED,
            video_asset_id=video_asset_id,
            video_playback_id=video_playback_id,
            duration_seconds=duration_seconds,
            upload_refusal=None,
        )
    )


#: The statuses a reviewer may act on, as the column stores them.
_REVIEWABLE = sorted(str(status) for status in REVIEWABLE_STATUSES)


def _watchable() -> Any:
    """A clip a reviewer may watch: received, reviewable, and playable."""
    invite = ThankYouVideoInvite
    return invite.video_playback_id.is_not(None) & invite.status.in_(_REVIEWABLE)


def _admin_columns() -> list[Any]:
    """What a reviewer sees of an invite: never the digest or the host's ids."""
    invite = ThankYouVideoInvite
    return [
        invite.id,
        invite.campaign,
        invite.status,
        # Null for a deleted mentee: no account to credit (decision 372).
        case((live(_MENTEE), _MENTEE.id), else_=None).label("mentee_id"),
        _MENTEE.first_name.label("mentee_first_name"),
        _MENTEE.last_name.label("mentee_last_name"),
        invite.mentor_id,
        _MENTOR.first_name.label("mentor_first_name"),
        _MENTOR.last_name.label("mentor_last_name"),
        invite.consent_at,
        invite.consent_version,
        invite.duration_seconds,
        _watchable().label("has_clip"),
        invite.created_at,
        invite.updated_at,
        invite.reviewed_by,
        invite.reviewed_at,
        invite.review_reason,
        invite.reminded_at,
        func.now().label("read_at"),
    ]


def _with_last_reminder(found: Any) -> dict[str, Any]:
    """The row, with when the mentee was last reminded on the database's clock."""
    read = dict(found)
    read["last_reminded_at"] = last_reminded_at(
        status=read["status"],
        reminded_at=read["reminded_at"],
        asked_at=read["created_at"],
        consent_at=read["consent_at"],
        now=read["read_at"],
    )
    return read


def _both_live() -> Any:
    """Both people on the invite still live. A reviewer never lists, watches
    or judges a soft-deleted account's clip; only withdrawal reaches it, so it
    can be removed before the purge."""
    invite = ThankYouVideoInvite
    mentee, mentor = aliased(User), aliased(User)
    return and_(
        select(mentee.id).where(mentee.id == invite.mentee_id, live(mentee)).exists(),
        select(mentor.id).where(mentor.id == invite.mentor_id, live(mentor)).exists(),
    )


def _admin_select(*, deleted_too: bool = False) -> Any:
    invite = ThankYouVideoInvite
    query = (
        select(*_admin_columns())
        .join(_MENTEE, _MENTEE.id == invite.mentee_id)
        .join(_MENTOR, _MENTOR.id == invite.mentor_id)
    )
    return query if deleted_too else query.where(_both_live())


async def list_invites(
    session: AsyncSession,
    *,
    campaign: str,
    status: ThankYouInviteStatus | None,
    after: UUID | None,
    limit: int,
) -> tuple[list[dict[str, Any]], bool]:
    """A campaign's invites in the order they were made (ids are v7), and
    whether more follow."""
    invite = ThankYouVideoInvite
    query = _admin_select().where(invite.campaign == campaign)
    if status is not None:
        query = query.where(invite.status == status)
    if after is not None:
        query = query.where(invite.id > after)
    rows = (await session.execute(query.order_by(invite.id).limit(limit + 1))).mappings().all()
    return [_with_last_reminder(found) for found in rows[:limit]], len(rows) > limit


async def admin_invite(
    session: AsyncSession, invite_id: UUID, *, deleted_too: bool = False
) -> dict[str, Any] | None:
    """One invite as a reviewer sees it, or ``None``; ``deleted_too`` only for
    the withdrawal's answer (``_both_live``)."""
    query = _admin_select(deleted_too=deleted_too).where(ThankYouVideoInvite.id == invite_id)
    found = (await session.execute(query)).mappings().one_or_none()
    return None if found is None else _with_last_reminder(found)


async def review(
    session: AsyncSession,
    invite_id: UUID,
    *,
    verdict: ThankYouInviteStatus,
    reviewer: UUID,
    reason: str | None,
) -> ThankYouInviteStatus | None:
    """Store ``verdict`` while the clip is reviewable; the status it replaced,
    or ``None`` if nothing was written. The reviewer, the time and the reason
    are replaced together, so an earlier reason never explains a later verdict.

    The invite is locked first, so the status read is the one the write
    replaced: two verdicts at once decide one after the other."""
    invite = ThankYouVideoInvite
    was = await session.scalar(
        select(invite.status).where(invite.id == invite_id).with_for_update()
    )
    written = await session.execute(
        update(invite)
        .where(invite.id == invite_id, invite.status.in_(_REVIEWABLE), _both_live())
        .values(status=verdict, reviewed_by=reviewer, reviewed_at=func.now(), review_reason=reason)
        .returning(invite.id)
    )
    return None if written.scalar_one_or_none() is None else was


async def follow_approval(
    session: AsyncSession,
    invite_id: UUID,
    was: ThankYouInviteStatus,
    now: ThankYouInviteStatus,
    *,
    leaving: Collection[UUID] = (),
) -> None:
    """Queue `APPROVED_TAG`, or its removal, when the invite's status enters or
    leaves approved (`approved_tag_removal`). Does not commit.

    An add only for a live mentee. A removal for any mentee not erased: a
    soft-deleted contact keeps its tags at Emailit until the purge deletes it.
    **The tag is the mentee's, not the clip's**: no removal while another
    approved invite of theirs remains, other than this one and ``leaving``
    (the purge's). The mentee's row is locked first, so two invites of one
    mentee changing at once decide one after the other."""
    remove = approved_tag_removal(was, now)
    if remove is None:
        return
    invite, other = ThankYouVideoInvite, aliased(ThankYouVideoInvite)
    mentee = await session.scalar(select(invite.mentee_id).where(invite.id == invite_id))
    if mentee is None:
        return
    await session.execute(select(User.id).where(User.id == mentee).with_for_update(key_share=True))
    still_approved = (
        select(other.id)
        .where(
            other.mentee_id == mentee,
            other.status == ThankYouInviteStatus.APPROVED,
            other.id.not_in([invite_id, *leaving]),
        )
        .exists()
    )
    owed = await session.scalar(
        select(_MENTEE.id).where(
            _MENTEE.id == mentee,
            and_(not_(erased(_MENTEE)), not_(still_approved)) if remove else live(_MENTEE),
        )
    )
    if owed is None:
        return
    await enqueue_tag(
        session,
        entity_type=THANK_YOU_INVITE,
        entity_id=invite_id,
        recipient_id=mentee,
        tag=APPROVED_TAG,
        remove=remove,
    )


async def approved_with_mentor(session: AsyncSession, mentor_id: UUID) -> dict[UUID, UUID]:
    """The approved invites naming ``mentor_id``, by id, each with its mentee:
    the purge untags those mentees."""
    invite = ThankYouVideoInvite
    found = await session.execute(
        select(invite.id, invite.mentee_id).where(
            invite.mentor_id == mentor_id, invite.status == ThankYouInviteStatus.APPROVED
        )
    )
    return {row.id: row.mentee_id for row in found}


async def playable(session: AsyncSession, invite_id: UUID) -> str | None:
    """The playback id of an invite's clip a reviewer may watch, or ``None``."""
    invite = ThankYouVideoInvite
    found = await session.execute(
        select(invite.video_playback_id).where(invite.id == invite_id, _watchable(), _both_live())
    )
    return found.scalar_one_or_none()


async def lock_for_withdrawal(
    session: AsyncSession, invite_id: UUID
) -> tuple[ThankYouInviteStatus, str | None] | None:
    """The invite's status and the asset to delete, locked until the caller
    commits; ``None`` if there is no such invite."""
    invite = ThankYouVideoInvite
    found = (
        await session.execute(
            select(invite.status, invite.video_asset_id)
            .where(invite.id == invite_id)
            .with_for_update()
        )
    ).one_or_none()
    return None if found is None else (found[0], found[1])


async def withdraw(session: AsyncSession, invite_id: UUID) -> None:
    """Close the invite and forget its clip, which the caller has deleted at
    the host. The consent and any review stay, as the record of what happened."""
    invite = ThankYouVideoInvite
    await session.execute(
        update(invite)
        .where(invite.id == invite_id, invite.status != ThankYouInviteStatus.WITHDRAWN)
        .values(
            status=ThankYouInviteStatus.WITHDRAWN,
            video_upload_id=None,
            video_asset_id=None,
            video_playback_id=None,
        )
    )


async def lock_clip_assets(session: AsyncSession, user_id: UUID) -> list[str]:
    """Every clip at the host on an invite naming ``user_id``, as mentee or
    mentor, with **every** such invite locked until the caller commits (the
    purge): one with an upload in flight too, so its clip's webhook waits,
    finds the invite gone and deletes the clip itself."""
    invite = ThankYouVideoInvite
    found = await session.scalars(
        select(invite.video_asset_id)
        .where(or_(invite.mentee_id == user_id, invite.mentor_id == user_id))
        .order_by(invite.id)
        .with_for_update()
    )
    return [asset for asset in found.all() if asset is not None]


async def unstamp(
    session: AsyncSession, invite_id: UUID, *, stamped: dt.datetime, previous: dt.datetime | None
) -> None:
    """Put back the stamp before ``stamped``, for a reminder that did not go
    out, unless another reminder has been stamped since."""
    invite = ThankYouVideoInvite
    await session.execute(
        update(invite)
        .where(invite.id == invite_id, invite.reminded_at == stamped)
        .values(reminded_at=previous)
    )


@dataclass(frozen=True, slots=True)
class Claimed:
    """An invite claimed for one reminder: stamped at ``stamped`` (the
    database's time), with what the send needs and the stamp it replaced."""

    id: UUID
    campaign: str
    mentee_email: str
    previous: dt.datetime | None
    stamped: dt.datetime


async def claim_reminder(session: AsyncSession, invite_id: UUID) -> Claimed | RemindSkip:
    """Lock one invite, apply the 24-hour rule (`remind_skip`) and stamp it, or
    say why not; the caller commits before sending. The row lock makes the
    read and the stamp one step: a second claim waits, then reads the stamp."""
    invite = ThankYouVideoInvite
    found = (
        await session.execute(
            select(
                invite.campaign,
                invite.status,
                invite.expires_at,
                invite.created_at,
                invite.reminded_at,
                _MENTEE.email,
                _both_live(),
                func.now(),
            )
            .join(_MENTEE, _MENTEE.id == invite.mentee_id)
            .where(invite.id == invite_id)
            .with_for_update(of=invite)
        )
    ).one_or_none()
    if found is None or not found[6]:
        return RemindSkip.NOT_FOUND
    campaign, status, expires_at, asked_at, previous, email, _, now = found
    refused = remind_skip(
        status=status, expires_at=expires_at, reminded_at=previous, asked_at=asked_at, now=now
    )
    if refused is not None:
        return refused
    await session.execute(update(invite).where(invite.id == invite_id).values(reminded_at=now))
    return Claimed(invite_id, campaign, email, previous, now)
