"""Cells for a CSV the team opens in a spreadsheet.

A text cell starting with ``=``, ``+``, ``-``, ``@``, a tab or a carriage
return is run as a formula by Excel and Sheets, so text a user wrote (a
review, a name) could act in the reader's session. Such a cell gets a leading
``'``, which every spreadsheet reads as "this is text" (OWASP, CSV
injection). Numbers are left alone: a negative number is not text anyone
wrote.
"""

from __future__ import annotations

__all__ = ["safe_cell"]

FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")


def safe_cell(value: object) -> object:
    if isinstance(value, str) and value.startswith(FORMULA_STARTS):
        return "'" + value
    return value
