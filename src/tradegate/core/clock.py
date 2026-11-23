"""Wall-clock helper shared across tradegate components.

Components accept a ``clock`` callable defaulting to :func:`utc_now`; tests
inject a deterministic clock instead of monkeypatching wall time.
"""

from __future__ import annotations

from datetime import UTC, datetime


def utc_now() -> datetime:
    """Return the current time as a timezone-aware UTC ``datetime``."""
    return datetime.now(UTC)
