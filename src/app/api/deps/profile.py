"""A user's own profile, attributes, referrals, onboarding and images."""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, File, Path, Query, Request, UploadFile

from app.api.deps.bio_draft import queue_bio_draft
from app.api.deps.core import (
    BookingWindowDep,
    CurrentUserDep,
    LadderDep,
    OwnerDep,
    SessionDep,
    TargetUserDep,
    _configured,
    analytics_consent_of,
    get_storage,
    refuse_window_out_of_range,
    window_out_of_range,
)
from app.api.deps.files import too_large
from app.api.schemas.common import (
    LOOKUP_PAGE_SIZE,
    MAX_PAGE_SIZE,
    StorableText,
    clamp_limit,
    decode_cursor,
)
from app.api.schemas.onboarding import OnboardingStepWrite
from app.api.schemas.profile import (
    AwardPatch,
    AwardWrite,
    EducationPatch,
    EducationWrite,
    GoalWrite,
    MentorProfileWrite,
    UserLanguagesWrite,
    UserProfileWrite,
)
from app.api.schemas.referrals import (
    InviteLinkActiveWrite,
    InviteLinkWrite,
    ReferralClaim,
    ReferralWrite,
)
from app.core.errors import (
    ConfigurationError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from app.domain.assets import AssetKind
from app.domain.images import MAX_UPLOAD_BYTES, MAX_UPLOAD_MB
from app.domain.member_sync import MEMBER_FIELDS
from app.domain.referrals import claim_window
from app.domain.writing_assist import provenance_problem
from app.infra.db.application_guards import (
    refuse_clearing_help_areas,
    refuse_declined_booking_rules,
)
from app.infra.db.asset_store import clear_image, release_image, store_image, stored_avatar_focus
from app.infra.db.catalogue_store import LOOKUPS, list_lookup, search_institutions
from app.infra.db.credit_store import get_credit_summary
from app.infra.db.education_writer import create_education, delete_education, update_education
from app.infra.db.invite_links import (
    LinkState,
    ensure_invite_link,
    inviter_of,
    pick_handle,
    set_link_active,
)
from app.infra.db.member_sync import enqueue_member_sync
from app.infra.db.mentor_application_store import (
    SubmittedApplication,
    mark_approved_seen,
    submit_application,
)
from app.infra.db.notice_store import dismissed_notices
from app.infra.db.onboarding_store import get_onboarding, onboarding_state
from app.infra.db.onboarding_writer import (
    OnboardingResult,
    answers_complete,
    complete_onboarding,
    pay_if_answers_completed,
    record_last_step,
)
from app.infra.db.pending_requests import booking_counts
from app.infra.db.profile_store import (
    get_goal,
    get_mentor_profile,
    has_live_mentor_profile,
    list_awards,
    list_education,
    list_languages,
    stored_booking_window_days,
)
from app.infra.db.profile_writer import (
    create_award,
    create_mentor_profile,
    delete_award,
    delete_goal,
    refuse_invalid_mentor_profile,
    update_award,
    update_mentor_profile,
    upsert_goal,
    upsert_profile,
    write_languages,
)
from app.infra.db.referral_store import list_referrals
from app.infra.db.referral_writer import claim_referral, create_referral
from app.infra.db.session_stats import mentee_completed_sessions
from app.infra.db.user_links import links_of

# `get_session` is aliased: this module already has one, and it is the **database
# session** dependency at line 142. Two callables with that name in one file is a
# collision a reader resolves by scrolling, and the wrong one is a plausible
# mistake rather than an obvious error — `bubble_id` shadowed a local the same
# way in the M4 transform and raised `UnboundLocalError` far from the edit.
from app.infra.storage.supabase import SupabaseStorage

# --------------------------------------------------------------------------
# Reads, bound here rather than in the routes
#
# `api/` may not import `infra/` — non-negotiable #1, enforced by
# `check_layers.py`. This module is one of the two sanctioned exceptions, and
# that is not a loophole for the routes to reach through: what follows are
# **dependencies that return plain data**, so a route module imports only its
# schemas and these names, and never learns that a store exists.
#
# The alternative shapes were both worse. Re-exporting the store functions from
# here would satisfy the checker while changing nothing real. Adding
# `api/routes/` to the exempt list would weaken the config to pass, which the
# checker's own error message forbids.
# --------------------------------------------------------------------------


async def institution_results(
    session: SessionDep,
    q: Annotated[str, Query(description="What the user has typed so far."), StorableText] = "",
    limit: Annotated[int | None, Query(ge=1, le=MAX_PAGE_SIZE)] = None,
) -> list[dict[str, Any]]:
    """Institutions matching ``q``. Declares its own query parameters, so they
    still appear in the OpenAPI schema exactly as if the route named them."""
    return await search_institutions(session, q=q, limit=clamp_limit(limit))


InstitutionResultsDep = Annotated[list[dict[str, Any]], Depends(institution_results)]


async def lookup_page(
    session: SessionDep,
    catalogue: Annotated[str, Path(description="Which catalogue to list.")],
    q: Annotated[str | None, Query(description="Filter by display name."), StorableText] = None,
    limit: Annotated[int | None, Query(ge=1, le=LOOKUP_PAGE_SIZE)] = None,
    cursor: Annotated[str | None, Query(description="From a previous `next_cursor`.")] = None,
    common: Annotated[bool, Query(description="Only the common set — `languages` only.")] = False,
) -> tuple[list[dict[str, Any]], bool]:
    """One page of a lookup catalogue, and whether another follows."""
    if catalogue not in LOOKUPS:
        # 404 rather than 422: `/catalog/nonsense` is a URL that does not exist.
        raise NotFoundError(f"no catalogue named {catalogue!r}")
    return await list_lookup(
        session,
        catalogue,
        q=q,
        common=common,
        # A bigger default than the shared one: this serves select boxes, and
        # `countries` is 249 rows a client wants in a single call.
        limit=min(limit or LOOKUP_PAGE_SIZE, LOOKUP_PAGE_SIZE),
        cursor=decode_cursor(cursor),
    )


LookupPageDep = Annotated[tuple[list[dict[str, Any]], bool], Depends(lookup_page)]


async def target_education(user_id: TargetUserDep, session: SessionDep) -> list[dict[str, Any]]:
    return await list_education(session, user_id)


async def target_goal(user_id: TargetUserDep, session: SessionDep) -> dict[str, Any] | None:
    return await get_goal(session, user_id)


async def target_awards(user_id: TargetUserDep, session: SessionDep) -> list[dict[str, Any]]:
    return await list_awards(session, user_id)


async def target_mentor_profile(
    user_id: TargetUserDep, user: CurrentUserDep, session: SessionDep
) -> dict[str, Any] | None:
    """The profile, with `owner`: whether the caller is reading their own, which
    decides the owner-only fields an admin reading it does not get."""
    row = await get_mentor_profile(session, user_id)
    return None if row is None else row | {"owner": user_id == user["id"]}


EducationDep = Annotated[list[dict[str, Any]], Depends(target_education)]
GoalDep = Annotated[dict[str, Any] | None, Depends(target_goal)]
AwardsDep = Annotated[list[dict[str, Any]], Depends(target_awards)]
MentorProfileDep = Annotated[dict[str, Any] | None, Depends(target_mentor_profile)]


async def own_attributes(
    user: CurrentUserDep, session: SessionDep, ladder: LadderDep
) -> dict[str, Any]:
    """The caller's own four collections, for the one-call profile render.

    **The same store functions the `/users/{id}/...` dependencies above call.**
    Two queries producing one shape is the duplication non-negotiable #8 names;
    one query used twice is not, and `test_me_and_the_sub_resource_agree` fails
    the moment somebody re-implements either side.

    No authorization argument: `CurrentUserDep` *is* the caller, so there is no
    target to check.
    """
    user_id = user["id"]
    mentor_profile = await get_mentor_profile(session, user_id)
    goal = await get_goal(session, user_id)
    return {
        "education": await list_education(session, user_id),
        "goal": goal,
        "awards": await list_awards(session, user_id),
        # One query, the public profile's own (`list_languages`).
        "languages": await list_languages(session, user_id),
        # The settings page's own read (`links_of`, decision 275).
        "links": await links_of(session, user_id, published=False),
        "mentor_profile": mentor_profile,
        # One grouped query. Every caller may book, so it always runs; the
        # route gates only the mentor half.
        "booking_counts": await booking_counts(session, user_id, dt.datetime.now(dt.UTC)),
        # Everyone's: anyone signed in may book and spend.
        "credits": await get_credit_summary(session, user_id, ladder=ladder),
        "mentee_completed_sessions": await mentee_completed_sessions(session, user_id),
        # Completion's own facts, so `/me` and the `409` cannot disagree.
        "onboarding": await onboarding_state(session, user_id),
        # The cookie answer, null until given (PRD 30).
        "analytics_consent": analytics_consent_of(user),
        # The one-time notices dismissed, first first (decision 356).
        "seen_items": await dismissed_notices(session, user_id),
    }


OwnAttributesDep = Annotated[dict[str, Any], Depends(own_attributes)]


# The write side, bound here for the same reason the reads are: `api/` may not
# import `infra/`. Each dependency declares its own request body, so the payload
# still appears in the OpenAPI schema exactly as if the route named it, and a
# route module never learns that a writer exists.
#
# **Each one commits.** A route that forgot would answer 201 and persist
# nothing. Putting the commit beside the write leaves no second place to forget
# it — and for education, the institution and the entry are both written before
# that commit, which is what makes them one transaction.


async def own_referrals(user: CurrentUserDep, session: SessionDep) -> Sequence[Any]:
    """The caller's own invites. No authorization argument — `CurrentUserDep`
    *is* the caller, so there is no target to check."""
    return await list_referrals(session, user["id"])


OwnReferralsDep = Annotated[Sequence[Any], Depends(own_referrals)]


async def created_referral(
    payload: ReferralWrite, user: CurrentUserDep, session: SessionDep
) -> Any:
    referral = await create_referral(session, user["id"], payload.invitee_email)
    await session.commit()
    return referral


CreatedReferralDep = Annotated[Any, Depends(created_referral)]


def _claim_window(request: Request) -> dt.timedelta:
    """How old an account may be and still claim an invite, on this app's
    settings (`INVITE_CLAIM_WINDOW_HOURS`, decision 264)."""
    return claim_window(_configured(request))


#: The configured invite-claim window.
ClaimWindowDep = Annotated[dt.timedelta, Depends(_claim_window)]


async def claimed_referral(
    payload: ReferralClaim,
    user: CurrentUserDep,
    session: SessionDep,
    ladder: LadderDep,
    window: ClaimWindowDep,
) -> Any:
    """Attach the caller to an invite.

    **Finishing onboarding is what earns the referrer anything.** A claim by
    somebody who has not finished only attaches them; a claim by somebody who
    already has qualifies the invite in the same transaction, which can pay the
    referrer. That is why only a new account may claim (decision 264).
    """
    referral = await claim_referral(session, user["id"], payload.code, ladder=ladder, window=window)
    await session.commit()
    return referral


ClaimedReferralDep = Annotated[Any, Depends(claimed_referral)]


async def own_invite_link(user: CurrentUserDep, session: SessionDep) -> tuple[LinkState, bool]:
    """The caller's personal link, created on first ask: ``(state, created)``."""
    link = await ensure_invite_link(session, user["id"])
    await session.commit()
    return link


OwnInviteLinkDep = Annotated[tuple[LinkState, bool], Depends(own_invite_link)]


async def picked_invite_handle(
    payload: InviteLinkWrite, user: CurrentUserDep, session: SessionDep
) -> LinkState:
    link = await pick_handle(session, user["id"], payload.code)
    await session.commit()
    return link


PickedInviteHandleDep = Annotated[LinkState, Depends(picked_invite_handle)]


async def toggled_invite_link(
    payload: InviteLinkActiveWrite, user: CurrentUserDep, session: SessionDep
) -> LinkState:
    link = await set_link_active(session, user["id"], active=payload.active)
    await session.commit()
    return link


ToggledInviteLinkDep = Annotated[LinkState, Depends(toggled_invite_link)]


async def invite_inviter(code: str, session: SessionDep) -> Any:
    """Who the landing page may name for ``code``, or ``None`` (decision 256).

    **No token, and none is read**: the page renders before sign-in.
    """
    return await inviter_of(session, code)


InviterDep = Annotated[Any, Depends(invite_inviter)]


async def own_onboarding(user: CurrentUserDep, session: SessionDep) -> Any:
    """The caller's onboarding record, or 404.

    No authorization argument: `CurrentUserDep` *is* the caller, so there is no
    target to check.
    """
    row = await get_onboarding(session, user["id"])
    if row is None:
        raise NotFoundError("onboarding has not been started")
    return row


OwnOnboardingDep = Annotated[Any, Depends(own_onboarding)]


async def recorded_onboarding_step(
    payload: OnboardingStepWrite, user: CurrentUserDep, session: SessionDep, request: Request
) -> Any:
    """Save the caller's ``last_step`` and commit (decision 260).

    No authorization argument: `CurrentUserDep` *is* the caller, and the write
    names their id and no other.
    """
    row = await record_last_step(session, user["id"], payload.last_step)
    # Onboarding started is a lifecycle milestone (decision 380). A pending
    # sync is not queued twice, so a step saved again costs one lookup.
    await enqueue_member_sync(session, (user["id"],), settings=_configured(request))
    await session.commit()
    return row


RecordedOnboardingStepDep = Annotated[Any, Depends(recorded_onboarding_step)]


async def submitted_application(
    user: CurrentUserDep, session: SessionDep, request: Request
) -> SubmittedApplication:
    """Submit the caller's mentor application; the commit is here, so the
    submission, the admins' alert and the contact's sync (a lifecycle
    milestone, decision 380) are one transaction."""
    result = await submit_application(session, user["id"])
    await enqueue_member_sync(session, (user["id"],), settings=_configured(request))
    await session.commit()
    return result


SubmittedApplicationDep = Annotated[SubmittedApplication, Depends(submitted_application)]


async def seen_approval(user: CurrentUserDep, session: SessionDep) -> dt.datetime:
    """Record that the caller saw their approval; the commit is here."""
    seen = await mark_approved_seen(session, user["id"])
    await session.commit()
    return seen


SeenApprovalDep = Annotated[dt.datetime, Depends(seen_approval)]


async def completed_onboarding(
    user: CurrentUserDep, session: SessionDep, ladder: LadderDep, request: Request
) -> OnboardingResult:
    """Mark the caller's onboarding finished and top their month up to their
    credit level (decision 308).

    **One transaction, and the commit is here.** The completion and the grant
    are two facts that must not be separable: split across two transactions
    there is a state where somebody is marked complete and holds no credit, and
    nothing would revisit it — completion is recorded, so a retry is a no-op,
    and the credit is missing forever.

    No authorization argument: `CurrentUserDep` *is* the caller, so there is no
    target to check.

    A mentee's first completion then queues the background bio draft, after
    the commit (decision 269); a failed publish does not fail this.
    """
    result = await complete_onboarding(session, user["id"], ladder=ladder)
    # From "not complete" to "complete" at Emailit (decision 377), with it.
    await enqueue_member_sync(session, (user["id"],), settings=_configured(request))
    await session.commit()
    if result.drafts_bio:
        await queue_bio_draft(request, user["id"])
    return result


CompletedOnboardingDep = Annotated[OnboardingResult, Depends(completed_onboarding)]


async def created_education(
    payload: EducationWrite, user_id: OwnerDep, session: SessionDep
) -> tuple[UUID, bool]:
    result = await create_education(session, user_id, payload.model_dump())
    await session.commit()
    return result


async def updated_education(
    entry_id: UUID, payload: EducationPatch, user_id: OwnerDep, session: SessionDep
) -> bool:
    # `exclude_unset` is what makes this a PATCH: a field the client did not
    # send is absent, not null. Without it every omitted field would be written
    # as its default and a one-field edit would blank the rest.
    changed = await update_education(
        session, user_id, entry_id, payload.model_dump(exclude_unset=True)
    )
    await session.commit()
    return changed


async def deleted_education(entry_id: UUID, user_id: OwnerDep, session: SessionDep) -> bool:
    removed = await delete_education(session, user_id, entry_id)
    await session.commit()
    return removed


async def upserted_goal(
    payload: GoalWrite,
    user_id: OwnerDep,
    session: SessionDep,
    ladder: LadderDep,
    request: Request,
) -> UUID:
    """One goal per user, so this replaces rather than appends. A save that
    completes an onboarded mentee's answers pays the starter credit at once
    (`pay_if_answers_completed`, decision 358)."""
    complete_before = await answers_complete(session, user_id)
    goal_id: UUID = await upsert_goal(session, user_id, payload.model_dump(exclude_unset=True))
    await pay_if_answers_completed(
        session,
        user_id,
        complete_before=complete_before,
        ladder=ladder,
        now=dt.datetime.now(dt.UTC),
    )
    # A goal makes a mentee: the contact's role (decision 377).
    await enqueue_member_sync(session, (user_id,), settings=_configured(request))
    await session.commit()
    return goal_id


async def deleted_goal(user_id: OwnerDep, session: SessionDep, request: Request) -> bool:
    removed = await delete_goal(session, user_id)
    await enqueue_member_sync(session, (user_id,), settings=_configured(request))
    await session.commit()
    return removed


async def created_award(payload: AwardWrite, user_id: OwnerDep, session: SessionDep) -> UUID:
    award_id = await create_award(session, user_id, payload.model_dump())
    await session.commit()
    return award_id


async def updated_award(
    award_id: UUID, payload: AwardPatch, user_id: OwnerDep, session: SessionDep
) -> bool:
    changed = await update_award(session, user_id, award_id, payload.model_dump(exclude_unset=True))
    await session.commit()
    return changed


async def deleted_award(award_id: UUID, user_id: OwnerDep, session: SessionDep) -> bool:
    removed = await delete_award(session, user_id, award_id)
    await session.commit()
    return removed


async def created_mentor_profile(
    payload: MentorProfileWrite,
    user_id: OwnerDep,
    session: SessionDep,
    window: BookingWindowDep,
    request: Request,
) -> UUID:
    """A second application is a 409, not a second row.

    `uq_mentor_profiles_user_id` is what actually prevents the duplicate; this
    checks first so the caller gets a considered answer rather than a constraint
    violation surfacing as a 500.
    """
    refuse_window_out_of_range(payload.booking_window_days, window)
    if await has_live_mentor_profile(session, user_id):
        raise ConflictError("this user already has a mentor profile")

    profile_id = await create_mentor_profile(
        session, user_id, payload.model_dump(exclude_unset=True)
    )
    # `primary_role` is now mentor: the contact's role (decision 377).
    await enqueue_member_sync(session, (user_id,), settings=_configured(request))
    await session.commit()
    return profile_id


async def updated_mentor_profile(
    payload: MentorProfileWrite, user_id: OwnerDep, session: SessionDep, window: BookingWindowDep
) -> bool:
    stored = None
    if window_out_of_range(payload.booking_window_days, window):
        stored = await stored_booking_window_days(session, user_id)
    refuse_window_out_of_range(payload.booking_window_days, window, stored=stored)
    sent = payload.model_dump(exclude_unset=True)
    # A bad value is a `422` whatever the application state, so it is asked first.
    await refuse_invalid_mentor_profile(session, sent)
    await refuse_clearing_help_areas(session, user_id, sent)
    await refuse_declined_booking_rules(session, user_id, sent)
    changed = await update_mentor_profile(session, user_id, sent)
    await session.commit()
    return changed


async def upserted_profile(
    payload: UserProfileWrite,
    user_id: OwnerDep,
    session: SessionDep,
    ladder: LadderDep,
    request: Request,
) -> None:
    """The caller's profile. A save that completes an onboarded mentee's answers
    (origin lives here) pays the starter credit at once (decision 358)."""
    sent = payload.model_dump(exclude_unset=True)
    # Where the bio came from (decision 267): checked whole, before anything is written.
    if (problem := provenance_problem(sent)) is not None:
        raise ValidationError(problem[1], field_errors=(problem,))
    complete_before = await answers_complete(session, user_id)
    await upsert_profile(session, user_id, sent)
    await pay_if_answers_completed(
        session,
        user_id,
        complete_before=complete_before,
        ladder=ladder,
        now=dt.datetime.now(dt.UTC),
    )
    # A name or the chosen role is on the Emailit contact (decision 377).
    if sent.keys() & MEMBER_FIELDS:
        await enqueue_member_sync(session, (user_id,), settings=_configured(request))
    await session.commit()


CreatedEducationDep = Annotated[tuple[UUID, bool], Depends(created_education)]
UpdatedEducationDep = Annotated[bool, Depends(updated_education)]
DeletedEducationDep = Annotated[bool, Depends(deleted_education)]
UpsertedGoalDep = Annotated[UUID, Depends(upserted_goal)]
DeletedGoalDep = Annotated[bool, Depends(deleted_goal)]
CreatedAwardDep = Annotated[UUID, Depends(created_award)]
UpdatedAwardDep = Annotated[bool, Depends(updated_award)]
DeletedAwardDep = Annotated[bool, Depends(deleted_award)]
CreatedMentorProfileDep = Annotated[UUID, Depends(created_mentor_profile)]
UpdatedMentorProfileDep = Annotated[bool, Depends(updated_mentor_profile)]
UpsertedProfileDep = Annotated[None, Depends(upserted_profile)]


async def replaced_languages(
    payload: UserLanguagesWrite, user_id: OwnerDep, session: SessionDep
) -> None:
    entries = [entry.model_dump(exclude_unset=True) for entry in payload.languages]
    await write_languages(session, user_id, entries)
    await session.commit()


ReplacedLanguagesDep = Annotated[None, Depends(replaced_languages)]


#: The image rule every upload description states, and the field both uploads
#: take, described once from it.
IMAGE_RULE = f"JPEG, PNG or WebP, up to {MAX_UPLOAD_MB} MB"
IMAGE_FIELD = f"{IMAGE_RULE}."


async def _store_image(
    kind: AssetKind, upload: UploadFile, user_id: UUID, session: SessionDep, request: Request
) -> str:
    """Validate, re-encode, store, point the profile at it, drop the old one.

    **The body was already read before this ran** — FastAPI parses the multipart
    form to resolve `UploadFile`, spooling it to disk first. So the limit that
    saves the transfer lives in `api/limits.py`, and the one here is the limit on
    the *image*: read one byte past the cap and refuse if it arrives, which needs
    no trust in a header.
    """
    payload = await upload.read(MAX_UPLOAD_BYTES + 1)
    if len(payload) > MAX_UPLOAD_BYTES:
        raise ValidationError(f"that file is {too_large(MAX_UPLOAD_BYTES)}")

    # **Both of these block, so both go to a worker thread.** Decoding and
    # resizing is CPU-bound and the storage client is synchronous `httpx` —
    # awaiting either inline stalls *every other request* on this worker for the
    # duration of a full-size round trip. This is what FastAPI does with a `def`
    # endpoint; the storage client stays synchronous because the asset migration
    # script uses the same class outside any event loop.
    storage: SupabaseStorage = getattr(request.app.state, "storage", None) or get_storage()
    url, previous = await store_image(session, storage, kind, user_id, payload)
    await session.commit()

    # **After the commit, and never fatal** — `release_image`'s contract.
    if previous and previous != url:
        await release_image(session, storage, user_id, kind, previous)

    return url


async def uploaded_avatar(
    request: Request,
    user_id: OwnerDep,
    session: SessionDep,
    file: Annotated[UploadFile, File(description=IMAGE_FIELD)],
) -> tuple[str, tuple[object, object]]:
    """The stored avatar's URL, and its focus as stored after the upload."""
    url = await _store_image(AssetKind.AVATAR, file, user_id, session, request)
    return url, await stored_avatar_focus(session, user_id)


async def uploaded_banner(
    request: Request,
    user_id: OwnerDep,
    session: SessionDep,
    file: Annotated[UploadFile, File(description=IMAGE_FIELD)],
) -> str:
    return await _store_image(AssetKind.BANNER, file, user_id, session, request)


async def _removed_image(
    kind: AssetKind, request: Request, user_id: OwnerDep, session: SessionDep
) -> None:
    """Unset the owner's image of this kind, then delete its object. Idempotent.

    **Clear and commit first; the object is a best-effort clean-up after.** So a
    removal with nothing to delete — no image, or a legacy URL — is the promised
    `204` even on a deployment with no storage configured, and a clean-up that
    cannot run (no storage settings, or the bucket failing) leaves an orphan
    rather than failing a change that is already done. `drop_url` already never
    raises; a missing configuration is the same kind of skip.
    """
    previous = await clear_image(session, user_id, kind)
    await session.commit()
    if previous is None:
        return
    try:
        storage: SupabaseStorage = getattr(request.app.state, "storage", None) or get_storage()
    except ConfigurationError:
        return
    await release_image(session, storage, user_id, kind, previous)


async def removed_banner(request: Request, user_id: OwnerDep, session: SessionDep) -> None:
    await _removed_image(AssetKind.BANNER, request, user_id, session)


async def removed_avatar(request: Request, user_id: OwnerDep, session: SessionDep) -> None:
    await _removed_image(AssetKind.AVATAR, request, user_id, session)


UploadedAvatarDep = Annotated[tuple[str, tuple[object, object]], Depends(uploaded_avatar)]
UploadedBannerDep = Annotated[str, Depends(uploaded_banner)]
RemovedBannerDep = Annotated[None, Depends(removed_banner)]
RemovedAvatarDep = Annotated[None, Depends(removed_avatar)]
