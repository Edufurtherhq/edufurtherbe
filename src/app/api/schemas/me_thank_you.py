"""A mentor's thank-you reveal, as the player reads it (decision 373).

**An allowlist**: the videos' playback ids and tokens, and the mentee's first
name and initial. No invite, user or asset id, no address, no surname.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

__all__ = ["RevealClipRead", "RevealVideoRead", "ThankYouRevealRead"]


class RevealVideoRead(BaseModel):
    """One video the player can play."""

    playback_id: str = Field(description="The video's signed playback id on the host (Mux).")
    playback_token: str = Field(
        description=(
            "Plays this video only, for two hours from the answer. A credential: "
            "never store or log it; fetch the reveal again for a fresh one."
        )
    )


class RevealClipRead(RevealVideoRead):
    """A mentee's approved thank-you clip."""

    mentee_first_name: str | None = Field(description="The mentee's first name, if they have one.")
    mentee_last_initial: str | None = Field(
        description="The first letter of their surname, as a review's byline shows it; never more."
    )
    duration_seconds: int | None = Field(description="The clip's length, when the host said.")


class ThankYouRevealRead(BaseModel):
    """The team's thank-you and the caller's own clips."""

    notice_key: str = Field(
        description=(
            "Close the player under this key with `PUT /me/seen-items/{key}`, so it "
            "opens by itself once and stays replayable from here."
        )
    )
    seen: bool = Field(description="Whether the caller already closed it (`notice_key`).")
    team_video: RevealVideoRead | None = Field(
        description=(
            "The team's video, the same for every mentor; `null` when the team "
            "has none, and then `clips` is never empty."
        )
    )
    clips: list[RevealClipRead] = Field(
        description="The caller's approved clips, the first approved first. Often empty."
    )
