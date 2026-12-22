"""What `test_identity_load.py` shares with other test modules."""

from typing import Any

CREATED = "2023-12-07T18:36:46.179Z"


MODIFIED = "2025-11-06T11:52:41.383Z"


def record(**overrides: Any) -> dict[str, Any]:
    """A canonical record, as the M1b reader emits one."""
    base: dict[str, Any] = {
        "bubble_id": "1701974206179x877854702892984200",
        "email": "sadeleke2019@gmail.com",
        "👥Role": "Mentor",
        "UserTimezonID": "America/New_York",
        "created_at": CREATED,
        "modified_at": MODIFIED,
        "First Name": "Sakiratu",
        "Last Name": "Adeleke",
        "Slug": "sakiratu-adeleke",
    }
    return base | overrides
