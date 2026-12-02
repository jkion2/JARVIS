"""Time handling in one place.

Rule of thumb used throughout JARVIS: store and compare in UTC, convert to the user's
timezone only for input ("6pm") and display. The clock is a class rather than calls to
datetime.now() so tests can freeze time.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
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

    def llm_time_context(self) -> str:
        """Current time plus the dates of the coming week, for the model.

        Small models are bad at weekday arithmetic: benchmarking showed one mapping
        "Friday" to Saturday's date every time. Listing the dates removes the need to work
        them out: 'Now: Wednesday 2026-12-02 14:30 EST. Next days: Thu 2026-12-03, ...'
        """
        today = self.now().date()
        upcoming = ", ".join(f"{(today + timedelta(days=i)):%a %Y-%m-%d}" for i in range(1, 8))
        return f"Now: {self.describe_now()}. Next days: {upcoming}"


def fmt_local(dt: datetime, clock: Clock) -> str:
    """Format a datetime for the user, e.g. 'Wed Dec 02 6:00 PM'."""
    return clock.localize(dt).strftime("%a %b %d ") + fmt_time(dt, clock)


def fmt_time(dt: datetime, clock: Clock) -> str:
    """Just the local time of day, e.g. '6:00 PM'."""
    return clock.localize(dt).strftime("%I:%M %p").lstrip("0")
