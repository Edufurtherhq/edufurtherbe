"""Thank-you videos: what the invite page reads and sends, what the video
host's webhook is answered with, and marketing's review (decision 372).

No body carries the link's token or its digest, an upload or asset id, or an
address: the page already holds its token, and a response is one more place to
leak one from. Only a reviewer's playback answer names the clip, signed for
minutes.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from typing import Annotated, Any, Self
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictBool

from app.api.schemas.common import Normalised
from app.domain.consent import CONSENT_VERSION_MAX_LENGTH
from app.domain.enums import ThankYouInviteStatus, UploadRefusal
from app.domain.thank_you_reminders import MAX_REMIND_BATCH, RemindSkip
from app.domain.thank_you_videos import REVIEW_REASON_MAX_LENGTH

__all__ = [
    "AdminThankYouPlaybackRead",
    "AdminThankYouVideoRead",
    "ThankYouInviteRead",
    "ThankYouRemindRead",
    "ThankYouRemindSkip",
    "ThankYouRemindWrite",
    "ThankYouReviewWrite",
    "ThankYouUploadRead",
    "ThankYouUploadWrite",
    "VideoEventRead",
]


class ThankYouInviteRead(BaseModel):
    """What the invite page shows."""

    mentee_first_name: str | None = Field(description="The invited mentee's first name.")
    mentor_first_name: str | None = Field(description="The mentor they are asked to thank.")
    mentor_slug: str | None = Field(
        description="The mentor's public profile handle, to link their profile; null without one."
    )
    status: ThankYouInviteStatus = Field(
        description=(
            "`invited` until a clip is received, then `uploaded`, and `approved` or "
            "`rejected` once reviewed. Only `invited` takes an upload. A withdrawn "
            "invite is a `404`, never a status here."
        )
    )
    max_seconds: int = Field(description="The longest clip to record, in seconds.")
    send_by: date = Field(
        description="The last day the link takes a clip (UTC); it opens nothing after."
    )
    upload_refusal: UploadRefusal | None = Field(
        default=None,
        description=(
            "Why the last upload was refused, while `status` is `invited`: `too_long` "
            "(past `max_seconds`; ask for a shorter clip) or `failed` (the video host "
            "could not process it; ask to try again). The clip was deleted and a new "
            "upload is welcome. Null when nothing was refused, and once a new upload "
            "starts."
        ),
    )


def _ticked(value: bool) -> bool:
    """Only a ticked box is consent. `Literal[True]` alone also takes `1`."""
    if value is not True:
        raise ValueError("the consent box must be ticked")
    return value


class ThankYouUploadWrite(BaseModel):
    """The mentee's consent, given with the request for an upload URL."""

    model_config = ConfigDict(extra="forbid", strict=True)

    consent: Annotated[StrictBool, AfterValidator(_ticked)] = Field(
        description="The consent box, ticked: must be literally `true`, else `422`.",
        json_schema_extra={"const": True},
    )
    consent_version: str = Field(
        min_length=1,
        max_length=CONSENT_VERSION_MAX_LENGTH,
        description="The version of the consent wording the mentee was shown.",
    )


class ThankYouUploadRead(BaseModel):
    """Where the browser sends the clip, once."""

    upload_url: str = Field(
        description=(
            "A one-time URL: `PUT` the file to it from this site's origin. It is a "
            "credential: never store, log or share it."
        )
    )


class VideoEventRead(BaseModel):
    """A video host's webhook delivery was handled."""

    recorded: bool = Field(description="Whether the delivery changed or confirmed an invite.")


class AdminThankYouVideoRead(BaseModel):
    """One invite as marketing reviews it. Either person's names may be null:
    a migrated account may have none, and a purged one has none."""

    id: UUID
    campaign: str
    status: ThankYouInviteStatus = Field(
        description=(
            "`invited` (no clip yet), `uploaded` (waiting for review), `approved` "
            "(only these ever reach the mentor), `rejected`, or `withdrawn` (the "
            "clip was deleted from the host on request)."
        )
    )
    mentee_id: UUID | None = Field(
        description=(
            "The mentee, to credit through `POST /admin/credits`; null when their "
            "account is deleted or purged, which cannot be credited."
        )
    )
    mentee_first_name: str | None
    mentee_last_name: str | None
    mentor_id: UUID
    mentor_first_name: str | None
    mentor_last_name: str | None
    consent_at: datetime | None = Field(description="When the mentee ticked the consent box.")
    consent_version: str | None = Field(description="The consent wording's version they saw.")
    duration_seconds: int | None = Field(description="The clip's length, once received.")
    has_clip: bool = Field(
        description="Whether there is a clip to watch: received, and not withdrawn."
    )
    created_at: datetime
    updated_at: datetime
    reviewed_by: UUID | None = Field(
        description="The admin who gave the current verdict; null before one, or if removed."
    )
    reviewed_at: datetime | None
    review_reason: str | None = Field(
        description="The reviewer's reason for the current verdict, if they gave one."
    )
    last_reminded_at: datetime | None = Field(
        description=(
            "When the mentee was last reminded: by an admin, or by the campaign's "
            "automatic reminders 3 and 6 days after the ask (counted from "
            "`created_at`, only before an upload began). Null if never."
        )
    )

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Self:
        return cls(**{name: row[name] for name in cls.model_fields})


class ThankYouReviewWrite(Normalised):
    """An approval or a rejection, with an optional reason. **Optional body.**"""

    # A misspelt key must be a `422`, never a silent "no reason" that wipes one.
    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(
        default=None,
        max_length=REVIEW_REASON_MAX_LENGTH,
        description=(
            f"Why, for other reviewers; never shown to the mentee or the mentor. "
            f"Trimmed; blank is `null`; 1 to {REVIEW_REASON_MAX_LENGTH} characters. "
            "Replaces any earlier reason, so it always explains the current verdict."
        ),
    )


class AdminThankYouPlaybackRead(BaseModel):
    """A signed playback of one clip, for a reviewer to watch it."""

    playback_id: str = Field(description="The host's playback id: give it to the player.")
    token: str = Field(
        description=(
            "The signed playback token for that id: give it to the player. A "
            "credential until it expires: never store, log or share it."
        )
    )
    expires_at: datetime = Field(description="When the token stops playing; ask again after.")


class ThankYouRemindWrite(BaseModel):
    """The invites whose mentees to remind."""

    model_config = ConfigDict(extra="forbid")

    invite_ids: list[UUID] = Field(
        min_length=1,
        max_length=MAX_REMIND_BATCH,
        description=f"1 to {MAX_REMIND_BATCH} invite ids; a repeated id counts once.",
    )


class ThankYouRemindSkip(BaseModel):
    """An invite that was not reminded, and why."""

    id: UUID
    reason: RemindSkip = Field(
        description=(
            "`not_found` (no such invite, or an account closed), `not_invited` (a "
            "clip is in, or it was withdrawn), `expired` (the link no longer opens), "
            "`reminded_recently` (a reminder, by an admin or automatic, was sent in "
            "the last 24 hours or is due in the next 24), `opted_out` (the mentee "
            "unsubscribed from marketing email or from the campaign), `no_contact` "
            "(the email provider has no contact for the mentee in the campaign, e.g. "
            "their address changed since the ask), `send_failed` (the provider failed "
            "before anything was sent; try again), or `send_unknown` (the last call "
            "failed and the reminder may have gone out: counted as sent for 24 hours)."
        )
    )


class ThankYouRemindRead(BaseModel):
    """Which mentees were reminded, and which were not."""

    sent: list[UUID] = Field(description="The invites whose mentee was reminded, in request order.")
    skipped: list[ThankYouRemindSkip] = Field(
        description="The invites not reminded, in request order, each with its reason."
    )
