from datetime import datetime, timezone


def utc_iso(dt: datetime | None) -> str | None:
    """Return a timezone-aware UTC ISO-8601 string (postfixed with +00:00)
    so JS can render it as the correct instant. Naive stored datetimes are
    assumed to be UTC (the app stores datetime.utcnow())."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()