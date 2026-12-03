"""What every recorded consent shares, wherever it is given (rule 8: one
definition): the analytics answer (`attribution`) and the thank-you video
upload (decision 372) both store the wording's version the person saw."""

__all__ = ["CONSENT_VERSION_MAX_LENGTH"]

#: The longest consent-wording version a consent may name.
CONSENT_VERSION_MAX_LENGTH = 64
