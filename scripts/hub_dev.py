"""Run the hub page locally with sample data and a fake brain, to work on the UI.

uv run python scripts/hub_dev.py      then open http://127.0.0.1:8799/hub/#token=dev
"""

import asyncio
from datetime import timedelta

from jarvis.brain_api import BrainAPI
from jarvis.clock import Clock
from jarvis.hub import Hub
from jarvis.hub.web import HubWebConfig
from jarvis.memory import Database


class EchoBrain:
    async def respond(self, user_id: int, text: str, *, spoken: bool = False) -> str:
        await asyncio.sleep(0.6)
        return f"Certainly, sir. (You said: {text})"


async def main() -> None:
    db = Database(":memory:")
    await db.connect()
    clock = Clock("America/New_York")
    hub = Hub(db, clock)
    now = clock.now()
    await db.add_feed(
        "kalshibot",
        "alert",
        "Crashed: exit code 1",
        "Traceback ... KeyError: 'price'",
        now - timedelta(hours=3),
    )
    await db.add_feed(
        "backup",
        "info",
        "Nightly backup finished",
        "12.4 GB in 18 minutes",
        now - timedelta(hours=2),
    )
    await db.add_feed(
        "JARVIS", "info", "Good morning! Here's your briefing", "", now - timedelta(minutes=40)
    )
    await db.add_feed("kalshibot", "alert", "Made $1,140 today", "", now - timedelta(minutes=5))
    for task in (
        "Push the JARVIS commits",
        "Email Prof. Rivera about the lab",
        "Renew the domain (Friday)",
    ):
        await db.add_desk_task(task)
    api = BrainAPI(EchoBrain(), 1, "dev", port=8799, hub=hub, hub_config=HubWebConfig())  # type: ignore[arg-type]
    await api.start()
    print("Hub on http://127.0.0.1:8799/hub/#token=dev")
    await asyncio.sleep(5)
    await hub.presence("resume")  # a greeting arrives shortly after the page opens
    await asyncio.Event().wait()


asyncio.run(main())
