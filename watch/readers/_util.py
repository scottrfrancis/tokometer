"""Small helpers shared by the readers."""
from __future__ import annotations

from datetime import datetime, timezone


def iso_ms(ms) -> str:
    """Epoch milliseconds as a UTC ISO string, "" when it is not a usable number."""
    try:
        dt = datetime.fromtimestamp(int(ms) / 1000.0, tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return ""
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (dt.microsecond // 1000)
