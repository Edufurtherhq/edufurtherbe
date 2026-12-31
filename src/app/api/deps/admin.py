"""The admin surface: grants, institutions, mentor decisions, featured weeks."""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from typing import Annotated, Any
from uuid import UUID

from fastapi import Body, Depends, Query, Request
from pydantic import AwareDatetime
from sqlalchemy.exc import SQLAlchemyError

from app.api.deps.core import (
    ENDPOINT_ADMIN_CREDITS,
    GRANTED,
    CatalogueAdminDep,
    CreditAdminDep,
    IdempotencyKeyHeader,
    LadderDep,
    MentorAdminDep,
    OwnerDep,
    QueueViewerDep,
    SessionDep,
    _configured,
    claim_idempotency_key,
)
from app.api.deps.pagination import NextCursor, PageLimit, QueueLimit, queue_limit
from app.api.schemas.admin import (
    AdminNoteWrite,
    BulkDecisionWrite,
    FeaturedWrite,
    ListingRequest,
    MentorDecisionWrite,
    MergeRequest,
    SessionTypeLimitWrite,
)
from app.api.schemas.admin_credits import AdminCreditGrantWrite
from app.api.schemas.common import (
    clamp_limit,
    decode_cursor,
    encode_cursor,
)
from app.api.schemas.profile import PauseRequest
from app.core.errors import (
    NO_SUCH_MENTOR,
    NO_SUCH_SESSION,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from app.domain.enums import MentorStatusType
from app.domain.featured import week_start as week_of
from app.infra.db.account_purge import restore_account
from app.infra.db.admin_credits import grant_credits, list_admin_grants
from app.infra.db.admin_notes import add_note, list_notes
from app.infra.db.admin_store import (
    approve_institution,
    merge_institution,
    pending_institutions,
    pending_mentors,
)
from app.infra.db.engine import NoConnectionFree
from app.infra.db.featured_store import (
    featured_schedule,
    remove_featured,
    set_featured,
)
from app.infra.db.idempotency import Replayed, record_response
from app.infra.db.member_sync import enqueue_member_sync
from app.infra.db.mentor_status_store import (
    approve_application,
    decide,
    history,
    may_self_resume,
    pause,
    resume,
    set_listing,
)
from app.infra.db.missed_reasons import missed_reasons_of
from app.infra.db.session_type_limit import set_session_type_limit

logger = logging.getLogger(__name__)

# `get_session` is aliased: this module already has one, and it is the **database
# session** dependency at line 142. Two callables with that name in one file is a
# collision a reader resolves by scrolling, and the wrong one is a plausible
# mistake rather than an obvious error — `bubble_id` shadowed a local the same
# way in the M4 transform and raised `UnboundLocalError` far from the edit.


def _canonical_grant(payload: AdminCreditGrantWrite) -> dict[str, Any]:
    """The request as the endpoint actually treats it.

    Recipients sorted and deduplicated, because `grant_credits` does both and
    says so in the OpenAPI description. The fingerprint has to agree with the
    behaviour, or a legitimate retry looks like a new request.
    """
    body = payload.model_dump(mode="json")
    body["user_ids"] = sorted({str(user_id) for user_id in payload.user_ids})
    return body


async def granted_admin_credits(
    payload: AdminCreditGrantWrite,
    admin_id: CreditAdminDep,
    session: SessionDep,
    ladder: LadderDep,
    idempotency_key: Annotated[str, IdempotencyKeyHeader],
) -> tuple[dict[str, Any], int, bool]:
    """Reserve the key, write the lots, store the answer — one transaction.

    **Required rather than optional, for the reason booking gives**: this is
    money, and an optional header makes the guarantee opt-in for exactly the
    caller who most needs it. A double-submitted grant is not recoverable by
    the admin noticing — the credits are already spendable.

    **The key and the write commit together**, so a stored `201` for lots that
    were never inserted cannot replay ids of nothing.
    """
    reservation = await claim_idempotency_key(
        session,
        key=idempotency_key,
        user_id=admin_id,
        endpoint=ENDPOINT_ADMIN_CREDITS,
        # **Canonicalised, because the endpoint promises duplicates and order
        # do not matter.** `request_fingerprint` sorts object keys but leaves
        # list order alone, so a retry that deduped or reordered its
        # recipients — which the description tells clients is harmless —
        # hashes differently and is refused as a *different* request. The
        # admin then has no way to learn whether the first attempt landed,
        # which is the one question a retry is asking.
        body=_canonical_grant(payload),
    )
    if isinstance(reservation, Replayed):
        return reservation.body, reservation.status_code, True

    result = await grant_credits(
        session,
        admin_id=admin_id,
        user_ids=tuple(payload.user_ids),
        quantity=payload.quantity,
        note=payload.note,
        ladder=ladder,
        now=dt.datetime.now(dt.UTC),
    )
    body = {
        "granted": [str(user_id) for user_id in result.granted],
        "unresolved": [str(user_id) for user_id in result.unresolved],
        "quantity": payload.quantity,
    }
    # The answer and the lots commit together, so a stored response cannot
    # survive a crash that lost the credits it describes.
    await record_response(session, reservation, status_code=GRANTED, body=body)
    await session.commit()
    return body, GRANTED, False


async def admin_grant_history(
    _: CreditAdminDep,
    session: SessionDep,
    # `PageLimit`, not the `QueueLimit` the offset-paged admin queues use:
    # this one goes through `clamp_limit`, which caps at 50, so publishing 200
    # would advertise a bound the endpoint never satisfies.
    limit: PageLimit = None,
    cursor: NextCursor = None,
    granted_by: Annotated[
        uuid.UUID | None,
        Query(description="Narrow to one admin's grants."),
    ] = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """The history of admin credit grants, newest first.

    **Every admin sees every grant, including their own and each other's.** An
    audit only one person can read is not an audit — and the `granted_by` filter
    exists so somebody can narrow to their own without that being the default.

    Read by the same gate that writes: whoever may hand out credits may see what
    has been handed out, and splitting the two would let an admin create rows
    they cannot then review.
    """
    rows, has_more = await list_admin_grants(
        session,
        limit=clamp_limit(limit),
        after=decode_cursor(cursor),
        granted_by=granted_by,
    )
    # **Minted beside the decode**, the rule `mentor_page` states: issuing the
    # token where the sort key is known keeps the two halves of the codec from
    # drifting, which is the defect that once invalidated every cursor an
    # endpoint handed out.
    if not (has_more and rows):
        return rows, None
    last = rows[-1]
    return rows, encode_cursor(last["created_at"].isoformat(), last["id"])


AdminGrantHistoryDep = Annotated[
    tuple[list[dict[str, Any]], str | None], Depends(admin_grant_history)
]


async def pending_institution_rows(
    _: CatalogueAdminDep,
    session: SessionDep,
    limit: QueueLimit = None,
) -> list[dict[str, Any]]:
    return await pending_institutions(session, limit=queue_limit(limit))


async def approved_institution(
    institution_id: UUID, _: CatalogueAdminDep, session: SessionDep
) -> bool:
    changed = await approve_institution(session, institution_id)
    await session.commit()
    return changed


async def merged_institution(
    institution_id: UUID, payload: MergeRequest, _: CatalogueAdminDep, session: SessionDep
) -> int:
    """The repoint and the retirement commit together, or neither does."""
    moved = await merge_institution(
        session, losing_id=institution_id, winning_id=payload.winning_id
    )
    await session.commit()
    return moved


async def pending_mentor_rows(
    _: QueueViewerDep, session: SessionDep, limit: QueueLimit = None
) -> list[dict[str, Any]]:
    return await pending_mentors(session, limit=queue_limit(limit))


async def decided_mentor(
    user_id: UUID,
    payload: MentorDecisionWrite,
    admin_id: MentorAdminDep,
    session: SessionDep,
    request: Request,
    approve: Annotated[bool, Query(description="True to approve, false to decline.")] = True,
) -> bool:
    changed = await decide(
        session,
        user_id=user_id,
        admin_id=admin_id,
        approved=approve,
        note=payload.note(approve=approve),
    )
    # An approval makes a mentor: the contact's role (decision 377).
    if changed:
        await enqueue_member_sync(session, (user_id,), settings=_configured(request))
    await session.commit()
    return changed


async def featured_week_set(
    week_start: dt.date,
    payload: FeaturedWrite,
    admin_id: MentorAdminDep,
    session: SessionDep,
) -> dt.date:
    """An admin choosing a week's featured mentor (settled decision #188)."""
    await set_featured(
        session, week_start, payload.mentor_id, admin_id, now=dt.datetime.now(dt.UTC)
    )
    return week_start


async def featured_week_removed(
    week_start: dt.date, admin_id: MentorAdminDep, session: SessionDep
) -> bool:
    """An admin withdrawing their choice; the rotation resumes for that week."""
    del admin_id  # the gate is the point; who withdrew is not recorded
    return await remove_featured(session, week_start, now=dt.datetime.now(dt.UTC))


async def featured_weeks(
    admin_id: MentorAdminDep,
    session: SessionDep,
    since: Annotated[
        dt.date | None,
        Query(description="The earliest week to list. Default: eight weeks ago."),
    ] = None,
) -> list[dict[str, Any]]:
    """The featured schedule: past weeks and chosen future ones, newest first."""
    del admin_id
    start = since or week_of(dt.datetime.now(dt.UTC)) - dt.timedelta(weeks=8)
    return await featured_schedule(session, since=start)


FeaturedWeekSetDep = Annotated[dt.date, Depends(featured_week_set)]
FeaturedWeekRemovedDep = Annotated[bool, Depends(featured_week_removed)]
FeaturedWeeksDep = Annotated[list[dict[str, Any]], Depends(featured_weeks)]


async def listed_mentor(
    user_id: UUID,
    payload: ListingRequest,
    admin_id: MentorAdminDep,
    session: SessionDep,
    listed: Annotated[bool, Query(description="True to list, false to unlist.")] = True,
) -> bool:
    """An admin moving a mentor's listing without touching their approval.

    **A reason is required to unlist** (decision 298): other admins read it in
    the drawer, and a pause with no reason is one nobody can review. Asked here,
    at the edge, because `listed` is a query parameter the body cannot see.
    """
    if not listed and payload.reason is None:
        message = "say why, for the other admins"
        raise ValidationError(message, field_errors=(("/reason", message),))
    changed = await set_listing(
        session, user_id=user_id, admin_id=admin_id, listed=listed, reason=payload.reason
    )
    await session.commit()
    return changed


async def mentor_history(
    user_id: UUID,
    _: QueueViewerDep,
    session: SessionDep,
    limit: QueueLimit = None,
    status: Annotated[
        list[MentorStatusType] | None,
        Query(description="Repeat to widen: `?status=approved&status=declined`."),
    ] = None,
    since: Annotated[
        AwareDatetime | None,
        Query(description="Only events at or after this instant. Inclusive."),
    ] = None,
    until: Annotated[
        AwareDatetime | None,
        Query(description="Only events strictly before this instant. Exclusive."),
    ] = None,
) -> list[dict[str, Any]]:
    """One mentor's transitions, narrowed.

    **The range is validated here rather than in the store**, unlike `/slots`.
    There, an omitted `start` means the mentor's today and the default is only
    knowable after the query that finds them, so legality could not be decided
    at the edge. Here both bounds are absolute instants a caller either sent or
    did not, and nothing downstream can change them — so the edge is where it
    belongs.
    """
    if since is not None and until is not None and until <= since:
        raise ValidationError("`until` must be after `since`")
    return await history(
        session,
        user_id,
        limit=queue_limit(limit),
        kinds=status or (),
        since=since,
        until=until,
    )


async def paused_self(
    user_id: OwnerDep,
    session: SessionDep,
    payload: Annotated[PauseRequest, Body()],
) -> bool:
    """Refused while an admin's unlisting stands: pausing over it would make the
    newest unlisting the mentor's own, and their resume would then undo it (#75)."""
    outcome = await pause(
        session,
        user_id=user_id,
        return_on=payload.return_on,
        reason=payload.reason,
        note=payload.note,
        now=dt.datetime.now(dt.UTC),
    )
    if outcome == "refused":
        raise ConflictError(
            "an admin has unlisted this profile; only an admin can change its listing"
        )
    await session.commit()
    return outcome == "paused"


async def resumed_self(user_id: OwnerDep, session: SessionDep) -> bool:
    """Refused unless this mentor was the one who paused themselves.

    Checked here rather than in the route because the answer needs the database:
    it is the newest unlisting's reason, and an admin's unlisting must not be
    undoable by the person it concerns.
    """
    if not await may_self_resume(session, user_id):
        return False
    resumed = await resume(session, user_id=user_id)
    await session.commit()
    return resumed


async def restored_account(
    user_id: UUID, _: CatalogueAdminDep, session: SessionDep, request: Request
) -> bool:
    """A super admin restoring a self-deleted account inside its 30 days.

    **Super admin only** (`CatalogueAdminDep` is `require_admin()`, which admits
    nobody else): bringing back an account its owner deleted is support's act on
    the owner's request, not curation, and it is rare enough that one role can
    carry it.
    """
    restored = await restore_account(session, user_id, now=dt.datetime.now(dt.UTC))
    # Back in their audience at Emailit (decision 377).
    if restored:
        await enqueue_member_sync(session, (user_id,), settings=_configured(request))
    await session.commit()
    return restored


async def set_mentor_session_type_limit(
    user_id: UUID, payload: SessionTypeLimitWrite, admin: CatalogueAdminDep, session: SessionDep
) -> tuple[int, bool]:
    """Support raising or resetting one mentor's session-type limit (decision 286).

    **Super admin only** (`CatalogueAdminDep`): it changes what a mentor may
    publish. A user with no live mentor profile is a `404`.
    """
    result = await set_session_type_limit(session, user_id, payload.limit)
    if result is None:
        raise NotFoundError(NO_SUCH_MENTOR)
    await session.commit()
    # Who changed an entitlement, and to what: the record support asks for.
    logger.info(
        "session type limit for mentor %s set to %s by admin %s", user_id, payload.limit, admin
    )
    return result


async def session_missed_reasons(
    session_id: UUID, _: QueueViewerDep, session: SessionDep
) -> list[dict[str, Any]]:
    """Every reason sent for one session. Every live grant may look, as on the
    other admin reads; a party reads none, theirs included."""
    rows = await missed_reasons_of(session, session_id)
    if rows is None:
        raise NotFoundError(NO_SUCH_SESSION)
    return rows


async def mentor_notes(
    user_id: UUID, _: QueueViewerDep, session: SessionDep
) -> list[dict[str, Any]]:
    """One mentor's internal notes, oldest first. Every live grant may read."""
    rows = await list_notes(session, user_id)
    if rows is None:
        raise NotFoundError(NO_SUCH_MENTOR)
    return rows


async def added_note(
    user_id: UUID, payload: AdminNoteWrite, admin_id: MentorAdminDep, session: SessionDep
) -> dict[str, Any]:
    """An admin's note on a mentor. **`mentor_approval` and super admins**, as
    the decisions it sits beside: `limited_access` looks and does not act."""
    row = await add_note(session, mentor=user_id, author=admin_id, body=payload.body)
    if row is None:
        raise NotFoundError(NO_SUCH_MENTOR)
    await session.commit()
    return row


async def bulk_decided(
    payload: BulkDecisionWrite, admin_id: MentorAdminDep, session: SessionDep, request: Request
) -> tuple[list[UUID], list[UUID]]:
    """Approve each checked application, **each in its own transaction**.

    One failure must not undo the others, so each mentor commits alone, and a
    database error on one is rolled back, logged and reported in `failed`.
    Repeated ids count once. **With no connection free it stops**, and the rest
    are `failed` too: each would wait out the pool in turn. A second run finds
    nothing in review and approves nobody twice, so no key is needed to make a
    retry safe.
    """
    approved: list[UUID] = []
    failed: list[UUID] = []
    waiting = list(dict.fromkeys(payload.user_ids))
    for at, user_id in enumerate(waiting):
        try:
            done = await approve_application(
                session, user_id=user_id, admin_id=admin_id, note=payload.message
            )
            if done:
                await enqueue_member_sync(session, (user_id,), settings=_configured(request))
            await session.commit()
        except NoConnectionFree:
            logger.warning("bulk approve stopped: no database connection free")
            failed.extend(waiting[at:])
            break
        except SQLAlchemyError:
            await session.rollback()
            logger.exception("bulk approve failed for mentor %s", user_id)
            done = False
        (approved if done else failed).append(user_id)
    return approved, failed


PendingInstitutionsDep = Annotated[list[dict[str, Any]], Depends(pending_institution_rows)]
ApprovedInstitutionDep = Annotated[bool, Depends(approved_institution)]
MergedInstitutionDep = Annotated[int, Depends(merged_institution)]
PendingMentorsDep = Annotated[list[dict[str, Any]], Depends(pending_mentor_rows)]
DecidedMentorDep = Annotated[bool, Depends(decided_mentor)]
ListedMentorDep = Annotated[bool, Depends(listed_mentor)]
MentorHistoryDep = Annotated[list[dict[str, Any]], Depends(mentor_history)]
PausedSelfDep = Annotated[bool, Depends(paused_self)]
ResumedSelfDep = Annotated[bool, Depends(resumed_self)]
RestoredAccountDep = Annotated[bool, Depends(restored_account)]
SessionTypeLimitSetDep = Annotated[tuple[int, bool], Depends(set_mentor_session_type_limit)]
SessionMissedReasonsDep = Annotated[list[dict[str, Any]], Depends(session_missed_reasons)]

MentorNotesDep = Annotated[list[dict[str, Any]], Depends(mentor_notes)]
AddedNoteDep = Annotated[dict[str, Any], Depends(added_note)]
BulkDecidedDep = Annotated[tuple[list[UUID], list[UUID]], Depends(bulk_decided)]

AdminCreditGrantDep = Annotated[tuple[dict[str, Any], int, bool], Depends(granted_admin_credits)]
