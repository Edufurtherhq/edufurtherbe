"""A mentor's thank-you reveal, `GET /me/thank-you` (decision 373).

**Every way it is not there is one `404`**, the one an unknown admin route
gives: switched off (`THANK_YOU_REVEAL_ENABLED`), not ready (no video host to
sign it), a caller who never delivered a session, or nothing to play (no team
video and no clip). Off and not ready answer before the token is read, so
nothing says whether it exists. The team video is optional (owner,
2026-12-20): unset, the clips play alone. `CurrentUserDep` is the only
identity; nothing comes from the path. An admin's preview of the mentor is
refused `403` (decision 313).
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Annotated

from fastapi import Depends, Request

from app.api.deps.core import (
    NO_SUCH_ENDPOINT,
    CurrentUserDep,
    RefuseInPreviewDep,
    SessionDep,
    _configured,
)
from app.api.deps.thank_you_videos import video_host
from app.api.schemas.me_thank_you import RevealClipRead, RevealVideoRead, ThankYouRevealRead
from app.core.errors import NotFoundError
from app.domain.thank_you_reveal import (
    REVEAL_CAMPAIGN,
    REVEAL_NOTICE_KEY,
    REVEAL_PLAYBACK_LIFETIME,
)
from app.infra.clients.video_host import VideoHostPort
from app.infra.db.notice_store import dismissed_notices
from app.infra.db.thank_you_reveal_store import RevealClip, approved_clips, has_delivered

__all__ = ["OwnThankYouDep", "require_reveal_ready"]


def require_reveal_ready(request: Request) -> None:
    """`404` while the reveal is off or nothing could sign its videos."""
    settings = _configured(request)
    if not settings.thank_you_reveal_enabled or video_host(request).video_provider is None:
        raise NotFoundError(NO_SUCH_ENDPOINT)


def _tokens(host: VideoHostPort, playback_ids: Sequence[str]) -> list[str]:
    """One token per video, signed together off the loop."""
    return [host.playback_token(pid, lifetime=REVEAL_PLAYBACK_LIFETIME) for pid in playback_ids]


def _clip(clip: RevealClip, token: str) -> RevealClipRead:
    return RevealClipRead(
        playback_id=clip.video_playback_id,
        playback_token=token,
        mentee_first_name=clip.mentee_first_name,
        mentee_last_initial=clip.mentee_last_initial,
        duration_seconds=clip.duration_seconds,
    )


async def own_thank_you(
    request: Request, user: CurrentUserDep, session: SessionDep, refused: RefuseInPreviewDep
) -> ThankYouRevealRead:
    """The caller's reveal, or the one `404` if they never delivered a session
    or there is nothing to play.

    **Refused in a preview** (decision 313), as push and calendar are: the
    mentees consented to their mentor seeing the clips, not an admin, and the
    tokens would play them.
    """
    del refused
    caller = user["id"]
    if not await has_delivered(session, caller):
        raise NotFoundError(NO_SUCH_ENDPOINT)
    team = _configured(request).thank_you_team_playback_id
    clips = await approved_clips(session, caller, campaign=REVEAL_CAMPAIGN)
    if team is None and not clips:
        raise NotFoundError(NO_SUCH_ENDPOINT)
    seen = REVEAL_NOTICE_KEY in await dismissed_notices(session, caller)
    teams = [] if team is None else [team]
    tokens = await asyncio.to_thread(
        _tokens, video_host(request), [*teams, *(clip.video_playback_id for clip in clips)]
    )
    team_tokens, clip_tokens = tokens[: len(teams)], tokens[len(teams) :]
    return ThankYouRevealRead(
        notice_key=REVEAL_NOTICE_KEY,
        seen=seen,
        team_video=(
            None
            if team is None
            else RevealVideoRead(playback_id=team, playback_token=team_tokens[0])
        ),
        clips=[_clip(clip, token) for clip, token in zip(clips, clip_tokens, strict=True)],
    )


OwnThankYouDep = Annotated[ThankYouRevealRead, Depends(own_thank_you)]
