"""Time handling in one place.

Rule of thumb used throughout JARVIS: store and compare in UTC, convert to the user's
timezone only for input ("6pm") and display. The clock is a class rather than calls to
datetime.now() so tests can freeze time.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from zoneinfo import ZoneInfo


class Clock:
    def __init__(self, timezone: str, now_utc: Callable[[], datetime] | None = None) -> None:
        self.tz = ZoneInfo(timezone)
        self._now_utc = now_utc or (lambda: datetime.now(UTC))

    def now(self) -> datetime:
        """Current time in the user's timezone (timezone-aware)."""
        return self._now_utc().astimezone(self.tz)

    def localize(self, dt: datetime) -> datetime:
        """Treat a naive datetime as local time; convert an aware one to local time."""
        if dt.tzinfo is None:
            return dt.replace(tzinfo=self.tz)
        return dt.astimezone(self.tz)

    def describe_now(self) -> str:
        """Human/LLM-friendly current time, e.g. 'Wednesday 2026-12-02 14:30 EST'."""
        return self.now().strftime("%A %Y-%m-%d %H:%M %Z")


def fmt_local(dt: datetime, clock: Clock) -> str:
    """Format a datetime for the user, e.g. 'Wed Dec 02 6:00 PM'."""
    local = clock.localize(dt)
    return local.strftime("%a %b %d ") + local.strftime("%I:%M %p").lstrip("0")
