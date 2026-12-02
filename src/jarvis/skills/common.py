"""Helpers shared by several skills."""

import re

TIME_PATTERN = r"^([01]?\d|2[0-3]):[0-5]\d$"


def normalize_time(v: object) -> object:
    """Lenient pydantic 'before' validator for 24h 'HH:MM' fields.

    Small models sometimes send '9am', '7:15 pm' or '18:00:00' despite being asked for
    '18:00'. Convert those; leave anything else for the field's pattern to reject.
    """
    if not isinstance(v, str):
        return v
    m = re.fullmatch(r"\s*(\d{1,2})(?::(\d{2}))?(?::00)?\s*([ap])\.?m?\.?\s*", v.lower())
    if m:
        hour, minute, ampm = int(m[1]), int(m[2] or 0), m[3]
        if 1 <= hour <= 12:
            hour = hour % 12 + (12 if ampm == "p" else 0)
            return f"{hour:02d}:{minute:02d}"
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2}):00\s*", v)
    return f"{int(m[1]):02d}:{m[2]}" if m else v
