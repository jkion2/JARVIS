"""The hub: JARVIS's home on the PC. A live feed, the desk list, and greetings.

Lives on the always-on laptop (so the phone still works when the PC is off); the hub window
on the PC and the phone app are web pages that subscribe to it.

Greeting rules (the owner's): greet when *they* bring the PC back from sleep or off, never
when JARVIS woke it (e.g. to answer a question asked in the room). Windows reports three
events through small scheduled tasks on the PC (see deploy/windows/):
  resume  the PC woke from sleep. Greet, unless JARVIS sent the wake signal just before;
          then remember that a greeting is owed.
  logon   someone signed in (after a boot, or a sign-out). Greet.
  unlock  the lock screen was dismissed. Greet only if a greeting is owed: after a wake
          JARVIS caused, this is the moment the owner actually sat down.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from jarvis.clock import Clock
from jarvis.memory import Database, FeedItem
from jarvis.pc import PCBridge
from jarvis.spotify import Spotify

log = logging.getLogger(__name__)

JARVIS_WOKE_KEY = "hub_jarvis_woke_pc_at"
GREETING_OWED_KEY = "hub_greeting_owed"
GREETED_KEY = "hub_greeted_at"
OWN_WAKE_WINDOW = timedelta(minutes=3)  # a resume this soon after our wake signal is ours
DEDUPE = timedelta(minutes=2)  # resume + unlock a few seconds apart = one greeting
UNDELIVERED_TTL = timedelta(minutes=5)  # hold a greeting this long for the window to open
PRESENCE_EVENTS = ("resume", "logon", "unlock", "launch")  # launch: the JARVIS app opened


@dataclass
class _Pending:
    at: datetime
    event: dict[str, Any]


class Hub:
    def __init__(self, db: Database, clock: Clock) -> None:
        self.db = db
        self.clock = clock
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._undelivered: _Pending | None = None
        self.pc = PCBridge()  # sir's PC, when the JARVIS app there is connected
        self.spotify: Spotify | None = None  # for Spotify's login callback

    # --- live updates -----------------------------------------------------------------------

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        self._subscribers.add(queue)
        pending, self._undelivered = self._undelivered, None
        if pending and self.clock.now() - pending.at < UNDELIVERED_TTL:
            queue.put_nowait(pending.event)  # a greeting made before the window was open
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    def broadcast(self, event: dict[str, Any], *, hold_if_nobody: bool = False) -> None:
        if not self._subscribers and hold_if_nobody:
            self._undelivered = _Pending(self.clock.now(), event)
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:  # a stuck client; it'll resync from /state
                log.warning("Hub client too slow; dropping an update")

    # --- the feed ---------------------------------------------------------------------------

    async def post(self, source: str, title: str, body: str = "", level: str = "info") -> FeedItem:
        """Something happened: show it in the feed (and pop a notification for alerts)."""
        if level not in ("info", "alert"):
            raise ValueError("level must be 'info' or 'alert'")
        item = await self.db.add_feed(source, level, title, body, self.clock.now())
        self.broadcast({"type": "feed", "item": item.to_json()})
        return item

    # --- presence and greetings -------------------------------------------------------------

    async def jarvis_woke_pc(self) -> None:
        """Call just before sending the wake signal, so the resume that follows isn't greeted."""
        await self.db.kv_set(JARVIS_WOKE_KEY, self.clock.now().isoformat())

    async def presence(self, event: str) -> str | None:
        """Windows reported a presence event. Returns the greeting, if one was given.

        "launch" comes from the JARVIS window itself as it opens: the greeting goes back in
        the reply rather than out to the windows listening (one of those may be the window
        that was just closed, its connection not yet timed out).
        """
        if event not in PRESENCE_EVENTS:
            raise ValueError(f"unknown presence event {event!r}")
        now = self.clock.now()
        if event == "resume":
            woke = await self.db.kv_get(JARVIS_WOKE_KEY)
            if woke and now - datetime.fromisoformat(woke) < OWN_WAKE_WINDOW:
                log.info("PC resumed because JARVIS woke it: no greeting until sir sits down")
                await self.db.kv_set(GREETING_OWED_KEY, "1")
                return None
        elif event == "unlock" and not await self.db.kv_get(GREETING_OWED_KEY):
            return None
        greeted = await self.db.kv_get(GREETED_KEY)
        if greeted and now - datetime.fromisoformat(greeted) < DEDUPE:
            return None
        text = await self.greeting()
        await self.db.kv_set(GREETED_KEY, now.isoformat())
        await self.db.kv_set(GREETING_OWED_KEY, None)
        if event != "launch":
            self.broadcast({"type": "greeting", "text": text}, hold_if_nobody=True)
        log.info("Greeted sir (%s)", event)
        return text

    async def greeting(self) -> str:
        """What happened while sir was away, and what's waiting at the desk. Marks it told."""
        now = self.clock.now()
        hour = now.hour
        part = "morning" if 4 <= hour < 12 else "afternoon" if hour < 18 else "evening"
        lines = [f"Good {part}, sir."]

        unseen = await self.db.unseen_feed()
        alerts = [i for i in unseen if i.level == "alert"]
        if alerts:
            told = "; ".join(_spoken(i) for i in alerts[-3:])
            more = f", and {len(alerts) - 3} more in the feed" if len(alerts) > 3 else ""
            lines.append(f"While you were away: {told}{more}.")
        elif unseen:
            lines.append(
                f"Nothing urgent while you were away; {_count(len(unseen), 'update')} in the feed."
            )
        else:
            lines.append("Nothing needed you while you were away.")
        await self.db.mark_feed_seen([i.id for i in unseen], now)

        desk = await self.db.open_desk_tasks()
        if desk:
            items = ", ".join(t.text.rstrip(".") for t in desk[:3])
            lines.append(f"On your desk list: {items}" + (", and more." if len(desk) > 3 else "."))
        lines.append("What are we working on?")
        return " ".join(lines)


def _spoken(item: FeedItem) -> str:
    title = item.title.rstrip(".")
    return title if item.source == "JARVIS" else f"{item.source}: {title}"


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")
