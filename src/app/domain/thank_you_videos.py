"""Mentees' thank-you videos for their mentors (decision 372).

A mentee is invited by a one-time link to record a short thank-you; the clip is
held by an external video host, reviewed by marketing, and shown to the mentor
from a configured date. The invite's statuses and the hosts a clip can live on
are ``domain.enums.ThankYouInviteStatus`` and ``VideoProvider``, where every vocabulary
is declared; this module holds the rules the invite itself follows.
"""

__all__ = ["TOKEN_HASH_BYTES"]

#: An invite link's token is stored only as its SHA-256 digest, so a copy of
#: the database opens no links.
TOKEN_HASH_BYTES = 32
