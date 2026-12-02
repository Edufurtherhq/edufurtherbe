"""Thank-you videos: what the invite page reads and sends, and what the video
host's webhook is answered with (decision 372).

No body carries the link's token, an upload id or an address: the page already
holds its token, and a response is one more place to leak one from.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictBool

from app.domain.enums import ThankYouInviteStatus
from app.domain.thank_you_videos import CONSENT_VERSION_MAX_LENGTH

__all__ = ["ThankYouInviteRead", "ThankYouUploadRead", "ThankYouUploadWrite", "VideoEventRead"]


class ThankYouInviteRead(BaseModel):
    """What the invite page shows."""

    mentee_first_name: str | None = Field(description="The invited mentee's first name.")
    mentor_first_name: str | None = Field(description="The mentor they are asked to thank.")
    status: ThankYouInviteStatus = Field(
        description=(
            "`invited` until a clip is received, then `uploaded`, and `approved` or "
            "`rejected` once reviewed. Only `invited` takes an upload. A withdrawn "
            "invite is a `404`, never a status here."
        )
    )
    max_seconds: int = Field(description="The longest clip to record, in seconds.")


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
