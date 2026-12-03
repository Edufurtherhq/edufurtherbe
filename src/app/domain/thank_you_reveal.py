"""A mentor's thank-you reveal, `GET /me/thank-you` (decision 373).

The campaign's rules live in ``thank_you_videos``; this module holds only what
the mentor's player reads.
"""

from __future__ import annotations

import datetime as dt

from app.domain.thank_you_videos import DEFAULT_CAMPAIGN

__all__ = ["REVEAL_CAMPAIGN", "REVEAL_NOTICE_KEY", "REVEAL_PLAYBACK_LIFETIME"]

#: The campaign whose clips the reveal shows.
REVEAL_CAMPAIGN = DEFAULT_CAMPAIGN

#: The seen-item key (decision 356) the player is closed under, read off the
#: campaign (`thank-you-2026` is `thank-you:2026`), so next year's thank-you
#: opens by itself again.
REVEAL_NOTICE_KEY = ":".join(REVEAL_CAMPAIGN.rsplit("-", 1))

#: How long a reveal's playback token plays: far past a clip's length, so a
#: replay on the same page keeps working, and well under the host's cap, so a
#: removed clip stops playing soon after.
REVEAL_PLAYBACK_LIFETIME = dt.timedelta(hours=2)
