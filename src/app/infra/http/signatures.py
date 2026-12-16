"""The HMAC webhook providers sign a delivery with, and how fresh it must be.

Daily, Mux and Emailit all sign ``{timestamp}.{raw body}`` with HMAC-SHA256;
they differ only in how the key and the digest are written (base64 for Daily,
plain text and hex for Mux and Emailit). The digest is computed here once, so
the verifiers cannot drift on what is signed. Each compares in constant time.
The freshness window is here too, for every provider that documents one.
"""

from __future__ import annotations

import hashlib
import hmac
import re

__all__ = [
    "FUTURE_SKEW_SECONDS",
    "HEX_DIGEST",
    "SIGNATURE_TOLERANCE_SECONDS",
    "UNIX_SECONDS",
    "is_fresh",
    "timestamped_digest",
]

#: How old a delivery may be: the five minutes Mux's SDKs and Emailit's docs allow.
SIGNATURE_TOLERANCE_SECONDS = 300
#: How far ahead of our clock a delivery may claim to be. Clocks drift; a
#: timestamp further ahead than this is not drift.
FUTURE_SKEW_SECONDS = 60
#: A timestamp in whole Unix seconds, as Mux and Emailit send it.
UNIX_SECONDS = re.compile(r"[0-9]{1,12}")
#: A lowercase hex SHA-256 digest.
HEX_DIGEST = re.compile(r"[0-9a-f]{64}")


def timestamped_digest(key: bytes, timestamp: str, body: bytes) -> bytes:
    """HMAC-SHA256 under ``key`` over ``timestamp``, a dot, and the raw body."""
    return hmac.new(key, timestamp.encode() + b"." + body, hashlib.sha256).digest()


def is_fresh(timestamp: str, now: float) -> bool:
    """``timestamp`` (whole seconds, `UNIX_SECONDS`) is no older than
    `SIGNATURE_TOLERANCE_SECONDS` and no further ahead than
    `FUTURE_SKEW_SECONDS`: older is a replay, further ahead a broken clock."""
    sent = int(timestamp)
    return now - SIGNATURE_TOLERANCE_SECONDS <= sent <= now + FUTURE_SKEW_SECONDS
