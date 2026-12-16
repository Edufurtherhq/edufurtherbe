"""Proving a webhook delivery came from Emailit (PR 3, decision 381).

Emailit signs ``{timestamp}.{raw body}`` with HMAC-SHA256 keyed with the full
``whsec_`` secret and sends the hex digest in ``X-Emailit-Signature``, the
seconds in ``X-Emailit-Timestamp``. The vector is the one Emailit publishes.
"""

from __future__ import annotations

import hashlib
import hmac

import pytest

from app.infra.clients.emailit_webhooks import verify_emailit_signature
from app.infra.clients.scheduler import UntrustedCallbackError
from app.infra.http.signatures import FUTURE_SKEW_SECONDS, SIGNATURE_TOLERANCE_SECONDS

# Emailit's published test vector (docs: webhooks/request-signature), not a secret.
SECRET = "whsec_4f2a9c1e7b3d5a8f0e6c2b9d4a7f1e3c5b8d0a2f6e9c3b7d1a5f8e2c4b6d9a0f"  # noqa: S105  # gitleaks:allow
STAMP = "1790846045"
BODY = b'[{"event_id":"evt_2xGk7Nq1VbD5sR8tLmW3eYhC6aP","type":"email.delivered"}]'
SIGNATURE = "7242b580f77ec488f8ac21b57f092e3db61a431694f13074c7b4c85a4dd04be3"
NOW = float(STAMP)


def sign(body: bytes, stamp: str) -> str:
    return hmac.new(SECRET.encode(), f"{stamp}.".encode() + body, hashlib.sha256).hexdigest()


def verify(**changes: object) -> None:
    values: dict[str, object] = {
        "secret": SECRET,
        "timestamp": STAMP,
        "signature": SIGNATURE,
        "body": BODY,
        "now": NOW,
    } | changes
    verify_emailit_signature(**values)  # type: ignore[arg-type]


def test_emailits_published_vector_verifies() -> None:
    verify()


@pytest.mark.parametrize(
    "changes",
    [
        {"body": BODY + b" "},
        {"signature": SIGNATURE[:-1] + "0"},
        {"secret": SECRET.removeprefix("whsec_")},
        {"signature": ""},
        {"signature": SIGNATURE.upper()},
        {"timestamp": ""},
        {"timestamp": "1790846045.0"},
        {"secret": ""},
    ],
    ids=[
        "tampered-body",
        "wrong-signature",
        "secret-without-prefix",
        "no-signature",
        "uppercase-hex",
        "no-timestamp",
        "malformed-timestamp",
        "no-secret",
    ],
)
def test_anything_else_is_refused(changes: dict[str, object]) -> None:
    with pytest.raises(UntrustedCallbackError):
        verify(**changes)


@pytest.mark.parametrize("blank", ["", "  "])
def test_with_no_secret_even_a_delivery_signed_with_that_key_is_refused(blank: str) -> None:
    """Unset or blank must refuse everything: that key is one anybody holds."""
    forged = hmac.new(blank.encode(), f"{STAMP}.".encode() + BODY, hashlib.sha256).hexdigest()

    with pytest.raises(UntrustedCallbackError, match="not configured"):
        verify(secret=blank, signature=forged)


def test_a_delivery_inside_the_window_verifies_at_both_edges() -> None:
    old = str(int(NOW) - SIGNATURE_TOLERANCE_SECONDS)
    ahead = str(int(NOW) + FUTURE_SKEW_SECONDS)
    verify(timestamp=old, signature=sign(BODY, old))
    verify(timestamp=ahead, signature=sign(BODY, ahead))


@pytest.mark.parametrize("offset", [-SIGNATURE_TOLERANCE_SECONDS - 1, FUTURE_SKEW_SECONDS + 1])
def test_a_stale_or_future_delivery_is_refused(offset: int) -> None:
    """A replay, re-signed or not, is refused once outside the window."""
    stamp = str(int(NOW) + offset)
    with pytest.raises(UntrustedCallbackError):
        verify(timestamp=stamp, signature=sign(BODY, stamp))
