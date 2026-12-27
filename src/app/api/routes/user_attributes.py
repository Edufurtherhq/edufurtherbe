"""A user's own education, goals, awards and mentor profile.

**Addressed by user id, not by `/me/…`, and that is what makes them useful.** A
platform admin reviewing an application needs one user's education; a mentee
needs their own. Same resource, same shape, one implementation — the only
difference is who the caller is, and `TargetUserDep` resolves that in a single
statement before any of these handlers runs.

`GET /me` embeds all four for the common case of rendering a profile in one
call. It calls **these same store functions and these same response models**, so
the two paths cannot drift into two shapes — there is a test asserting the
payloads are identical.
"""

from __future__ import annotations

from fastapi import APIRouter, Response, status

from app.api.deps import (
    AwardsDep,
    BookingWindowDep,
    CreatedAwardDep,
    CreatedEducationDep,
    CreatedMentorProfileDep,
    DeletedAwardDep,
    DeletedEducationDep,
    DeletedGoalDep,
    EducationDep,
    GoalDep,
    MentorProfileDep,
    PausedSelfDep,
    RemovedAvatarDep,
    RemovedBannerDep,
    ReplacedLanguagesDep,
    ResponseWindowHoursDep,
    ResumedSelfDep,
    UpdatedAwardDep,
    UpdatedEducationDep,
    UpdatedMentorProfileDep,
    UploadedAvatarDep,
    UploadedBannerDep,
    UpsertedGoalDep,
    UpsertedProfileDep,
)
from app.api.deps.files import too_large
from app.api.deps.profile import IMAGE_RULE
from app.api.errors import with_declined
from app.api.limits import MAX_BODY_MB
from app.api.schemas.acks import CreatedRead, UpdatedRead
from app.api.schemas.common import AvatarFocusRead, Page
from app.api.schemas.profile import (
    AvatarUploadRead,
    AwardRead,
    BannerUploadedRead,
    EducationCreatedRead,
    EducationRead,
    GoalRead,
    ListingPausedRead,
    ListingResumedRead,
    MentorProfileRead,
)
from app.core.errors import (
    NO_GOAL,
    NO_MENTOR_PROFILE,
    NO_SUCH_AWARD,
    NO_SUCH_EDUCATION_ENTRY,
    NotFoundError,
)
from app.domain.goals import MAX_GOAL_COUNTRIES, MAX_GOAL_NEEDS
from app.domain.images import MAX_UPLOAD_BYTES

router = APIRouter(prefix="/api/v1/users/{user_id}", tags=["users"])

# One description, because the answer is the same on all four routes and a
# reader comparing them should not have to spot the difference.
SCOPED_RESPONSES: dict[int | str, dict[str, str]] = {
    status.HTTP_401_UNAUTHORIZED: {
        "description": "The bearer token is absent, malformed, expired or wrongly signed."
    },
    status.HTTP_404_NOT_FOUND: {
        "description": (
            "No such user, **or** not a user you may read. The two are "
            "deliberately indistinguishable: a 403 would confirm the account "
            "exists, which is exactly the fact worth withholding."
        )
    },
}


@router.get(
    "/education",
    response_model=Page[EducationRead],
    summary="A user's education history",
    description=(
        "Degrees held, most recent first.\n\n"
        "`school_name_raw` is **always** present; `institution` may be null when "
        "nothing in the catalogue matched what the user typed. The entry still "
        "displays, and can be linked later without the user re-entering it.\n\n"
        "An institution still awaiting review **is** returned here, unlike in "
        "search — this is the profile of the person who created it, and blanking "
        "their school while an admin looks at it would be the wrong answer."
    ),
    responses=SCOPED_RESPONSES,
)
async def education(rows: EducationDep) -> Page[EducationRead]:
    return Page(data=[EducationRead.from_row(row) for row in rows])


@router.get(
    "/goal",
    response_model=GoalRead,
    summary="A user's study goal",
    description=(
        "What the mentee is aiming for, with target countries, the kinds of "
        "help they want and the schools they are aiming for, in their order.\n\n"
        "**Singular: a user has at most one goal.** `mentee_goals.user_id` is "
        "unique, so this returns the goal or 404 rather than a collection that "
        "could only ever hold one item."
    ),
    responses=SCOPED_RESPONSES,
)
async def goal(row: GoalDep) -> GoalRead:
    if row is None:
        raise NotFoundError(NO_GOAL)
    return GoalRead.from_row(row)


@router.get(
    "/awards",
    response_model=Page[AwardRead],
    summary="A user's scholarships and awards",
    description=(
        "Self-reported, newest first. `verification_status` is carried honestly: "
        "**nothing verifies an award yet**, so every migrated row is unverified "
        "and that is a statement about the process, not about the holder."
    ),
    responses=SCOPED_RESPONSES,
)
async def awards(rows: AwardsDep) -> Page[AwardRead]:
    return Page(data=[AwardRead.from_row(row) for row in rows])


@router.get(
    "/mentor-profile",
    response_model=MentorProfileRead,
    summary="A user's mentor profile",
    description=(
        "**404 when the user is not a mentor**, rather than an empty object — "
        "an empty object would claim they are a mentor with nothing filled in, "
        "which is a different and wrong statement.\n\n"
        "`approval_status` and `listing_status` answer the question the owner "
        "actually has: why am I not showing up? They are not authorization "
        "claims — what a mentor may do follows from this row existing."
    ),
    responses=SCOPED_RESPONSES,
)
async def mentor_profile(
    row: MentorProfileDep, window: BookingWindowDep, response_hours: ResponseWindowHoursDep
) -> MentorProfileRead:
    if row is None:
        raise NotFoundError(NO_MENTOR_PROFILE)
    return MentorProfileRead.from_row(
        row, window, owner=row["owner"], response_window_hours=response_hours
    )


# --------------------------------------------------------------------------
# Writes
#
# **Owner only.** The reads above admit a live admin; these do not. An admin
# reviewing somebody's education is a review, and an admin silently editing it
# is an audit trail nobody has designed — so `OwnerDep` refuses where
# `TargetUserDep` would allow, and opening it later is additive.
# --------------------------------------------------------------------------

WRITE_RESPONSES: dict[int | str, dict[str, str]] = {
    status.HTTP_401_UNAUTHORIZED: {
        "description": "The bearer token is absent, malformed, expired or wrongly signed."
    },
    status.HTTP_404_NOT_FOUND: {
        "description": (
            "No such user or record, **or** not yours. Indistinguishable on "
            "purpose. **A platform admin also receives 404 here** — admins read "
            "these records, and do not write them."
        )
    },
    status.HTTP_422_UNPROCESSABLE_CONTENT: {"description": "The body failed validation."},
}

PAUSE_CONFLICT: dict[int | str, dict[str, str]] = {
    status.HTTP_409_CONFLICT: {
        "description": "An admin has unlisted this profile; only an admin can change it."
    }
}

CONFLICT_RESPONSE: dict[int | str, dict[str, str]] = {
    status.HTTP_409_CONFLICT: {"description": "This user already has a mentor profile."}
}


@router.post(
    "/education",
    response_model=EducationCreatedRead,
    status_code=status.HTTP_201_CREATED,
    summary="Add a degree",
    description=(
        "Send `institution_id` when the user picked a school from search. Send "
        "only `school_name_raw` when they typed one we do not hold — the server "
        "matches by name, and **creates an institution awaiting review** if "
        "nothing matches unambiguously, in the same transaction as this entry.\n\n"
        "A name the catalogue carries **twice** is queued, never linked: "
        "`City University` is a real university in three countries, and the "
        "country of study is derived from whichever one is chosen.\n\n"
        "Without a `degree_level_id`, the level is read from `degree_abbreviation` "
        '("PhD" or "Ph.D" is a doctorate); one no level offers leaves it null.\n\n'
        "`is_most_recent` clears the flag on the caller's other degrees, and the "
        "ticked degree leads the caller's education list, on their own profile and "
        "the public one; with none ticked, the newest by end date leads."
    ),
    responses=WRITE_RESPONSES,
)
async def add_education(created: CreatedEducationDep, response: Response) -> EducationCreatedRead:
    entry_id, institution_created = created
    response.headers["Location"] = f"/api/v1/users/me/education/{entry_id}"
    # `institution_created` is reported because the client should say so: the
    # school is saved but will not appear in search until an admin has seen it,
    # and silence there reads as search being broken.
    return EducationCreatedRead(id=entry_id, institution_created=institution_created)


@router.patch(
    "/education/{entry_id}",
    response_model=UpdatedRead,
    summary="Change a degree",
    description=(
        "Only the fields sent are changed. Absent is not null.\n\n"
        "An edit that sends `degree_abbreviation` without a `degree_level_id`, or a "
        "null `degree_level_id`, has its level read from the abbreviation, as adding "
        "a degree does. A level chosen separately from the abbreviation is kept, "
        "and clearing only the abbreviation keeps the level."
    ),
    responses=WRITE_RESPONSES,
)
async def edit_education(changed: UpdatedEducationDep) -> UpdatedRead:
    if not changed:
        raise NotFoundError(NO_SUCH_EDUCATION_ENTRY)
    return UpdatedRead(updated=True)


@router.delete(
    "/education/{entry_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a degree",
    description=(
        "**Soft** — the row is retained and stops being returned. "
        "`school_name_raw` is what makes an unmatched school recoverable, and a "
        "real delete would take it."
    ),
    responses=WRITE_RESPONSES,
)
async def remove_education(removed: DeletedEducationDep) -> None:
    if not removed:
        raise NotFoundError(NO_SUCH_EDUCATION_ENTRY)


@router.put(
    "/goal",
    response_model=CreatedRead,
    summary="Set a user's study goal",
    description=(
        "Creates the goal or replaces it — a user has at most one, so this is a "
        "`PUT` rather than a `POST` that would append.\n\n"
        "`country_ids` and `need_ids` are stored against the user, up to "
        f"{MAX_GOAL_COUNTRIES} countries and {MAX_GOAL_NEEDS} needs: one more is a "
        "`422` at the list and nothing is saved. Omit a list "
        "to leave it alone; send an empty one to clear it.\n\n"
        "`schools` belongs to the goal: up to ten, in your order, each "
        "`{institution_id?, school_name_raw}`. Sending it replaces the whole "
        "list; omitting it (or `null`) leaves it; `[]` clears it. A school is "
        "resolved as an education entry's is: a supplied `institution_id` must "
        "be one you could pick, or the school is saved unlinked; a name without "
        "one is matched against the catalogue, and an unmatched name is saved "
        "and queued for review."
    ),
    responses=WRITE_RESPONSES,
)
async def set_goal(goal_id: UpsertedGoalDep) -> CreatedRead:
    return CreatedRead(id=goal_id)


@router.delete(
    "/goal",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Clear a user's study goal",
    description=(
        "**A real delete** — `mentee_goals` has no soft-delete column, unlike "
        "education and awards. Its target countries, needs and schools go "
        "with it: all three reference the goal and cascade."
    ),
    responses=WRITE_RESPONSES,
)
async def clear_goal(removed: DeletedGoalDep) -> None:
    if not removed:
        raise NotFoundError(NO_GOAL)


@router.post(
    "/awards",
    response_model=CreatedRead,
    status_code=status.HTTP_201_CREATED,
    summary="Add a scholarship or award",
    description=(
        "Self-reported. `verification_status` is set by the platform, not by the "
        "holder — **nothing verifies an award yet**, so every row is unverified."
    ),
    responses=WRITE_RESPONSES,
)
async def add_award(award_id: CreatedAwardDep, response: Response) -> CreatedRead:
    response.headers["Location"] = f"/api/v1/users/me/awards/{award_id}"
    return CreatedRead(id=award_id)


@router.patch(
    "/awards/{award_id}",
    response_model=UpdatedRead,
    summary="Change an award",
    responses=WRITE_RESPONSES,
)
async def edit_award(changed: UpdatedAwardDep) -> UpdatedRead:
    if not changed:
        raise NotFoundError(NO_SUCH_AWARD)
    return UpdatedRead(updated=True)


@router.delete(
    "/awards/{award_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove an award",
    description="**Soft** — `user_awards` carries `deleted_at`, unlike goals.",
    responses=WRITE_RESPONSES,
)
async def remove_award(removed: DeletedAwardDep) -> None:
    if not removed:
        raise NotFoundError(NO_SUCH_AWARD)


@router.post(
    "/mentor-profile",
    response_model=CreatedRead,
    status_code=status.HTTP_201_CREATED,
    summary="Apply to be a mentor",
    description=(
        "Creates the profile with `approval_status` **pending** — the applicant "
        "does not decide whether they are approved — and flips `primary_role` to "
        "mentor so they land on the right dashboard.\n\n"
        "That flip grants nothing: `primary_role` picks a dashboard and is never "
        "an authorization claim. What a pending mentor may do follows from "
        "`approval_status`.\n\n"
        "An admin approves or declines it at "
        "`POST /admin/mentors/{user_id}/decision`, and **you are told either "
        "way** — approval also lists you, so you are live in search the moment "
        "it happens.\n\n"
        "**Creating the profile is not applying, and nobody is told.** It saves "
        "the first step of onboarding; admins are alerted when the mentor "
        "submits a complete application at "
        "`POST /api/v1/me/mentor-application/submit`."
    ),
    responses=WRITE_RESPONSES | CONFLICT_RESPONSE,
)
async def apply_as_mentor(profile_id: CreatedMentorProfileDep, response: Response) -> CreatedRead:
    response.headers["Location"] = "/api/v1/users/me/mentor-profile"
    return CreatedRead(id=profile_id)


@router.patch(
    "/mentor-profile",
    response_model=UpdatedRead,
    summary="Change a mentor profile",
    description=(
        "`approval_status`, `listing_status` and every audit field are not "
        "writable here — a mentor who could approve or relist themselves is not "
        "being reviewed. A mentor approved or in review keeps at least one help "
        "area: `offering_ids: []` that would leave none is a `422` at "
        "`/offering_ids`. Everything else stays editable while in review."
    ),
    responses=with_declined(WRITE_RESPONSES),
)
async def edit_mentor_profile(changed: UpdatedMentorProfileDep) -> UpdatedRead:
    if not changed:
        raise NotFoundError(NO_MENTOR_PROFILE)
    return UpdatedRead(updated=True)


@router.patch(
    "/profile",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Change a user's profile",
    description=(
        "Creates the profile row if there is not one — `/me` reports "
        "`has_profile: false` until a user first writes here.\n\n"
        "**`avatar_url` and `banner_url` are not writable.** Images are "
        "content-addressed in Supabase Storage (ADR 0019); accepting a URL would "
        "let a profile point at any host and bypass that entirely. Upload is a "
        "separate build.\n\n"
        "**`first_name` and `last_name` can be changed, never cleared** — a blank "
        "or `null` is a `422`. Renaming never changes the profile's link.\n\n"
        "**`avatar_focus` is your own crop** of the photo you have now: it "
        "replaces the detected one and needs a photo (`422` at `/avatar_focus` "
        "without one). A new photo replaces it.\n\n"
        "**`origin_country_id` and `current_country_id`** take a "
        "`/catalog/countries` id; one that names no country is a `422` at that "
        "field and nothing is saved. `null` clears either."
    ),
    responses=WRITE_RESPONSES,
)
async def edit_profile(_: UpsertedProfileDep) -> None:
    return None


@router.put(
    "/languages",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Set the languages a user speaks",
    description=(
        "Replaces the whole list — send every language the user speaks, not "
        "just the new one. Omitting a language removes it, which is the only "
        "way a client can express removal.\n\n"
        "**At most one may be primary.** Two would violate a unique index, so "
        "sending two is a 422 naming the problem rather than a 500 to decode. "
        "The same goes for listing one language twice.\n\n"
        "`proficiency` defaults to `fluent` when omitted."
    ),
    responses=WRITE_RESPONSES,
)
async def set_languages(_: ReplacedLanguagesDep) -> None:
    return None


@router.post(
    "/mentor-profile/pause",
    response_model=ListingPausedRead,
    summary="Take yourself off the mentor listing",
    description=(
        "Removes the mentor from the directory and leaves their approval "
        "untouched — a pause, not a withdrawal.\n\n"
        "Recorded with the mentor as the actor and `mentor_paused` as the "
        "reason, which is what lets them undo it.\n\n"
        "A `reason` is required and says why, for EduFurther only (decision 390); "
        "`other` also needs a `note`, and either missing is a `422`. Pausing "
        "again while paused changes the return date, reason and note. Any return "
        "to the listing clears all three.\n\n"
        "**`409` while an admin's unlisting stands.** Pausing over it would make "
        "the newest unlisting your own, and resuming would then undo the admin's "
        "decision — so only an admin can change that listing."
    ),
    responses=WRITE_RESPONSES | PAUSE_CONFLICT,
)
async def pause_listing(paused: PausedSelfDep) -> ListingPausedRead:
    if not paused:
        raise NotFoundError(NO_MENTOR_PROFILE)
    return ListingPausedRead(paused=True)


@router.post(
    "/mentor-profile/resume",
    response_model=ListingResumedRead,
    summary="Return to the mentor listing",
    description=(
        "Only undoes **your own** pause. A mentor an admin unlisted cannot "
        "relist themselves — otherwise a suspension is a button the suspended "
        "person can press — and a mentor who was never approved has nothing to "
        "return to.\n\n"
        "Both refusals are 404, indistinguishable from having no profile."
    ),
    responses=WRITE_RESPONSES,
)
async def resume_listing(resumed: ResumedSelfDep) -> ListingResumedRead:
    if not resumed:
        raise NotFoundError("this listing is not yours to resume")
    return ListingResumedRead(resumed=True)


IMAGE_DESCRIPTION = (
    "Send the image as `multipart/form-data` under the field name `file`. "
    f"{IMAGE_RULE} — **decided from the bytes**, so the `Content-Type` "
    "the client declares is not consulted.\n\n"
    "The image is **re-encoded**, which is what removes camera metadata: a phone "
    "photo carries the GPS coordinates it was taken at, and a profile is public.\n\n"
    "Larger images are **resized, not refused** — an avatar is stored at 512px on "
    "its longest edge and a banner at 1500px. A smaller image is left alone "
    "rather than enlarged.\n\n"
    "The previous image is deleted once the new one is in place. Paths are keyed "
    "on the user and on the content, so nothing another profile relies on is "
    "touched, and re-uploading the same image deletes nothing."
)

#: The write refusals plus the two an upload adds. The 422 wording is replaced
#: rather than inherited: "the body failed validation" tells somebody sending a
#: photo nothing about which of the four reasons applied.
UPLOAD_RESPONSES: dict[int | str, dict[str, str]] = {
    **WRITE_RESPONSES,
    status.HTTP_413_CONTENT_TOO_LARGE: {
        "description": (
            f"The request body exceeds {MAX_BODY_MB} MB. Refused from `Content-Length` before "
            "anything is read when one is sent, and counted as it arrives when "
            "one is not — a chunked upload is bounded either way."
        )
    },
    status.HTTP_422_UNPROCESSABLE_CONTENT: {
        "description": (
            "The file is empty, is not a JPEG, PNG or WebP, "
            f"is {too_large(MAX_UPLOAD_BYTES)}, "
            "or declares more pixels than we will decode."
        )
    },
}


@router.post(
    "/avatar",
    response_model=AvatarUploadRead,
    summary="Upload a profile picture",
    description=IMAGE_DESCRIPTION,
    responses=UPLOAD_RESPONSES,
)
async def upload_avatar(uploaded: UploadedAvatarDep) -> AvatarUploadRead:
    url, (x, y) = uploaded
    return AvatarUploadRead(avatar_url=url, avatar_focus=AvatarFocusRead.of(x, y))


@router.post(
    "/banner",
    response_model=BannerUploadedRead,
    summary="Upload a profile banner",
    description=IMAGE_DESCRIPTION,
    responses=UPLOAD_RESPONSES,
)
async def upload_banner(url: UploadedBannerDep) -> BannerUploadedRead:
    return BannerUploadedRead(banner_url=url)


@router.delete(
    "/banner",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove the profile banner",
    description=(
        "Unsets the banner, so the cover shows `cover_color` and `cover_art` again, "
        "and deletes the stored image. `204` whether or not there was one."
    ),
)
async def remove_banner(_: RemovedBannerDep) -> None:
    return None


@router.delete(
    "/avatar",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove the profile photo",
    description=(
        "Unsets the photo and its `avatar_focus`, so the UI falls back to the "
        "initials avatar, and deletes the stored image. `204` whether or not there "
        "was one. Owner only: anyone else gets `404`."
    ),
)
async def remove_avatar(_: RemovedAvatarDep) -> None:
    return None
