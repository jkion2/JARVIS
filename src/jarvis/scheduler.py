"""Background jobs that message the user proactively.

`periodic()` turns any "do one round of work" coroutine into a loop that runs forever,
logging (not crashing on) errors. The bot starts these loops once it's connected:
reminders, the alert-digest flush, the monitor, and the morning briefing.

Reminders are deliberately simple: poll SQLite every N seconds instead of setting one
in-memory timer per reminder. Polling survives restarts for free (the database is the
source of truth), and reminders that came due while JARVIS was down are sent, marked late,
when it comes back. None of this calls the LLM, so it all works when the GPU PC is off.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from datetime import timedelta
from typing import Any

from jarvis.clock import Clock, fmt_local
from jarvis.memory import Database

log = logging.getLogger(__name__)

Notify = Callable[[int, str], Awaitable[None]]  # (user_id, text)

LATE_THRESHOLD = timedelta(minutes=5)


def periodic(
    step: Callable[[], Awaitable[object]], interval_seconds: float, name: str
) -> Callable[[], Coroutine[Any, Any, None]]:
    """Return a job that calls `step` every `interval_seconds`, forever."""

    async def loop() -> None:
        log.info("Started %s (every %.0fs)", name, interval_seconds)
        while True:
            try:
                await step()
            except Exception:
                log.exception("%s failed; will retry", name)
            await asyncio.sleep(interval_seconds)

    return loop


class ReminderScheduler:
    def __init__(self, db: Database, clock: Clock, notify: Notify) -> None:
        self.db = db
        self.clock = clock
        self.notify = notify

    async def run_once(self) -> int:
        """Send every due reminder. Returns how many were sent."""
        now = self.clock.now()
        sent = 0
        for r in await self.db.due_reminders(now):
            text = f"⏰ **Reminder:** {r.text}"
            if now - r.due_at > LATE_THRESHOLD:
                text += f"\n_(late, was due {fmt_local(r.due_at, self.clock)})_"
            try:
                await self.notify(r.user_id, text)
            except Exception:
                # Leave it unsent; the next poll retries (e.g. Discord briefly down).
                log.exception("Failed to deliver reminder #%d", r.id)
                continue
            await self.db.mark_reminder_sent(r.id, now)
            log.info("Delivered reminder #%d", r.id)
            sent += 1
        return sent
