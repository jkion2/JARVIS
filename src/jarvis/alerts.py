"""Alert delivery with muting.

Every alert is logged to SQLite. When not muted it's DM'd immediately; while muted it's
held, and when the mute ends all held alerts go out as one digest. The mute end time is
stored in the database, so a restart doesn't lose it.

Reminders and the morning briefing deliberately bypass this: you asked for those, so
muting *alerts* shouldn't silence them.
"""

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime

from jarvis.clock import Clock, fmt_local
from jarvis.memory import Database

log = logging.getLogger(__name__)

MUTE_KEY = "alerts_muted_until"


class AlertManager:
    def __init__(
        self,
        db: Database,
        clock: Clock,
        notify: Callable[[int, str], Awaitable[None]],
        owner_id: int,
    ) -> None:
        self.db = db
        self.clock = clock
        self.notify = notify
        self.owner_id = owner_id

    async def muted_until(self) -> datetime | None:
        """When the current mute ends, or None if alerts aren't muted."""
        value = await self.db.kv_get(MUTE_KEY)
        if value is None:
            return None
        until = datetime.fromisoformat(value)
        return until if until > self.clock.now() else None

    async def send(self, text: str) -> None:
        if await self.muted_until():
            await self.db.add_alert(text, self.clock.now(), delivered=False)
            log.info("Alert held (muted): %s", text)
            return
        try:
            await self.notify(self.owner_id, text)
        except Exception:
            # Couldn't reach Discord; keep it queued so flush() retries it.
            log.exception("Failed to deliver alert; will retry")
            await self.db.add_alert(text, self.clock.now(), delivered=False)
            return
        await self.db.add_alert(text, self.clock.now(), delivered=True)

    async def mute(self, until: datetime) -> None:
        await self.db.kv_set(MUTE_KEY, until.isoformat())
        log.info("Alerts muted until %s", until.isoformat())

    async def unmute(self) -> None:
        await self.db.kv_set(MUTE_KEY, None)
        await self.flush()

    async def flush(self) -> int:
        """If not muted, deliver held alerts as one digest. Called periodically."""
        if await self.muted_until():
            return 0
        held = await self.db.undelivered_alerts()
        if not held:
            return 0
        if await self.db.kv_get(MUTE_KEY) is not None:
            await self.db.kv_set(MUTE_KEY, None)  # the mute has expired; tidy up
        lines = [f"• {fmt_local(a.created_at, self.clock)}: {a.text}" for a in held]
        # Held because of a mute, or because Discord was unreachable when they happened.
        header = "🔔 **Alerts you missed:**"
        try:
            await self.notify(self.owner_id, header + "\n" + "\n".join(lines))
        except Exception:
            log.exception("Failed to deliver held alerts; will retry")
            return 0
        await self.db.mark_alerts_delivered([a.id for a in held], self.clock.now())
        return len(held)
