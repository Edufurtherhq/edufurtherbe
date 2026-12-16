"""Proving a webhook delivery came from Emailit (decision 381).

Emailit signs ``{X-Emailit-Timestamp}.{raw body}`` with HMAC-SHA256 under the
webhook's secret, **the full ``whsec_`` string as the key** (not stripped, not
decoded), and sends the lowercase hex digest in ``X-Emailit-Signature``. Each
retry is re-signed with a fresh timestamp, so the five-minute window holds for
retries too.
"""

from __future__ import annotations

import hmac

from app.infra.clients.scheduler import UntrustedCallbackError
from app.infra.http.signatures import HEX_DIGEST, UNIX_SECONDS, is_fresh, timestamped_digest

__all__ = ["SIGNATURE_HEADER", "TIMESTAMP_HEADER", "verify_emailit_signature"]

SIGNATURE_HEADER = "X-Emailit-Signature"
TIMESTAMP_HEADER = "X-Emailit-Timestamp"


def verify_emailit_signature(
    *, secret: str, timestamp: str, signature: str, body: bytes, now: float
) -> None:
    """Prove a delivery came from Emailit, recently, or raise
    `UntrustedCallbackError`. **The raw body is what is verified**, never a
    re-serialised parse. Compared in constant time."""
    if not secret.strip():
        raise UntrustedCallbackError("emailit webhook verification is not configured")
    if not UNIX_SECONDS.fullmatch(timestamp) or not HEX_DIGEST.fullmatch(signature):
        raise UntrustedCallbackError("the emailit signature headers are malformed")
    expected = timestamped_digest(secret.encode(), timestamp, body).hex()
    if not hmac.compare_digest(signature, expected):
        raise UntrustedCallbackError("the webhook signature does not match its body")
    if not is_fresh(timestamp, now):
        raise UntrustedCallbackError("the webhook timestamp is outside the tolerance")
