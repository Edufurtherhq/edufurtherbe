"""The HMAC two webhook providers sign a delivery with.

Daily and Mux both sign ``{timestamp}.{raw body}`` with HMAC-SHA256; they differ
only in how the key and the digest are written (base64 for Daily, plain text
and hex for Mux). The digest is computed here once, so the two verifiers
cannot drift on what is signed. Each verifier compares in constant time.
"""

from __future__ import annotations

import hashlib
import hmac

__all__ = ["timestamped_digest"]


def timestamped_digest(key: bytes, timestamp: str, body: bytes) -> bytes:
    """HMAC-SHA256 under ``key`` over ``timestamp``, a dot, and the raw body."""
    return hmac.new(key, timestamp.encode() + b"." + body, hashlib.sha256).digest()
