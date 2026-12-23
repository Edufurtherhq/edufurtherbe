"""What `test_push_sessions.py` shares with other test modules."""

from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


def opens(url: str) -> str:
    """Where a push leads, without its utm_* tags (decision 336 tests those)."""
    parts = urlsplit(url)
    kept = [(k, v) for k, v in parse_qsl(parts.query) if not k.startswith("utm_")]
    return urlunsplit(parts._replace(query=urlencode(kept)))
