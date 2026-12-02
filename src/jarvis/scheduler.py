"""Background jobs that message the user proactively.

Phase 2: delivers due reminders. Phase 3 adds the morning briefing and service checks.

Deliberately simple: poll SQLite every N seconds instead of setting one in-memory timer per
reminder. Polling survives restarts for free (the database is the source of truth), and
reminders that came due while JARVIS was down are sent, marked late, when it comes back.
None of this calls the LLM, so reminders still arrive when the GPU PC is off.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta

from jarvis.clock import Clock, fmt_local
from jarvis.memory import Database

log = logging.getLogger(__name__)

Notify = Callable[[int, str], Awaitable[None]]  # (user_id, text)

LATE_THRESHOLD = timedelta(minutes=5)


class ReminderScheduler:
    def __init__(self, db: Database, clock: Clock, notify: Notify, poll_seconds: float) -> None:
        self.db = db
        self.clock = clock
        self.notify = notify
        self.poll_seconds = poll_seconds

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

    async def run_forever(self) -> None:
        log.info("Reminder scheduler started (every %.0fs)", self.poll_seconds)
        while True:
            try:
                await self.run_once()
            except Exception:
                log.exception("Reminder scheduler iteration failed")
            await asyncio.sleep(self.poll_seconds)
