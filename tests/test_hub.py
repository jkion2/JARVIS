import asyncio
import json

import aiohttp.test_utils as atu
import pytest

from jarvis.brain_api import BrainAPI
from jarvis.hub import Hub
from jarvis.hub.web import HubWebConfig
from jarvis.hub.wol import magic_packet, parse_mac
from jarvis.memory import Database
from jarvis.skills import SkillContext
from jarvis.skills.base import NoParams
from jarvis.skills.builtin.desk import (
    AddDeskTask,
    AddDeskTaskParams,
    CompleteDeskTask,
    CompleteDeskTaskParams,
    ListDeskTasks,
)
from tests.conftest import OWNER, FakeClock

AUTH = {"Authorization": "Bearer owner-code"}
EVENTS_AUTH = {"Authorization": "Bearer events-code"}


@pytest.fixture
def hub(db: Database, clock: FakeClock) -> Hub:
    return Hub(db, clock)


# --- desk list --------------------------------------------------------------------------


async def test_desk_list_skills(ctx: SkillContext) -> None:
    await AddDeskTask(ctx).run(AddDeskTaskParams(text="Push the commits"))
    await AddDeskTask(ctx).run(AddDeskTaskParams(text="Email the professor"))
    listing = await ListDeskTasks(ctx).run(NoParams())
    assert "#1: Push the commits" in listing and "#2: Email the professor" in listing
    assert "done" in await CompleteDeskTask(ctx).run(CompleteDeskTaskParams(task_id=1))
    assert "no open" in await CompleteDeskTask(ctx).run(CompleteDeskTaskParams(task_id=1))
    assert [t.text for t in await ctx.db.open_desk_tasks()] == ["Email the professor"]


# --- greetings --------------------------------------------------------------------------


async def test_greeting_tells_alerts_and_desk_list_then_marks_them_seen(
    hub: Hub, db: Database
) -> None:
    await hub.post("kalshibot", "Crashed at 3 AM", level="alert")
    await hub.post("backup", "Finished", level="info")
    await db.add_desk_task("Push the commits.")
    text = await hub.greeting()
    # 14:30 local in the test clock
    assert text.startswith("Good afternoon, sir.")
    assert "While you were away: kalshibot: Crashed at 3 AM." in text
    assert "On your desk list: Push the commits." in text
    assert text.endswith("What are we working on?")
    assert await db.unseen_feed() == []  # told once, not again next time
    assert "Nothing needed you" in await hub.greeting()


async def test_greets_when_sir_wakes_the_pc(hub: Hub) -> None:
    assert await hub.presence("resume") is not None


async def test_no_greeting_when_jarvis_woke_the_pc_until_sir_unlocks(
    hub: Hub, clock: FakeClock
) -> None:
    await hub.jarvis_woke_pc()
    clock.advance(seconds=8)
    assert await hub.presence("resume") is None  # JARVIS's own wake, e.g. a room question
    clock.advance(minutes=20)
    assert await hub.presence("unlock") is not None  # now sir has actually sat down
    clock.advance(minutes=30)
    assert await hub.presence("unlock") is None  # an ordinary unlock later: no greeting


async def test_old_jarvis_wake_doesnt_suppress_a_later_resume(hub: Hub, clock: FakeClock) -> None:
    await hub.jarvis_woke_pc()
    clock.advance(minutes=10)
    assert await hub.presence("resume") is not None


async def test_unlock_alone_never_greets(hub: Hub) -> None:
    assert await hub.presence("unlock") is None


async def test_resume_then_unlock_greets_once(hub: Hub, clock: FakeClock) -> None:
    assert await hub.presence("resume") is not None
    clock.advance(seconds=20)
    assert await hub.presence("logon") is None


async def test_greeting_waits_for_the_window_to_open(hub: Hub, clock: FakeClock) -> None:
    text = await hub.presence("logon")  # signed in; the hub window opens a few seconds later
    clock.advance(seconds=10)
    queue = hub.subscribe()
    assert queue.get_nowait() == {"type": "greeting", "text": text}


async def test_rejects_unknown_presence_event(hub: Hub) -> None:
    with pytest.raises(ValueError):
        await hub.presence("teleport")


# --- web API ----------------------------------------------------------------------------


class FakeBrain:
    def __init__(self) -> None:
        self.asked: list[str] = []

    async def respond(self, user_id: int, text: str, *, spoken: bool = False) -> str:
        assert user_id == OWNER
        self.asked.append(text)
        return f"Certainly, sir: {text}"


async def client_for(hub: Hub, brain: FakeBrain | None = None) -> atu.TestClient:
    config = HubWebConfig(
        voice_url="https://pc.example/", voice_token="voice-code", events_token="events-code"
    )
    api = BrainAPI(brain or FakeBrain(), OWNER, "owner-code", hub=hub, hub_config=config)  # type: ignore[arg-type]
    client = atu.TestClient(atu.TestServer(api.app()))
    await client.start_server()
    return client


async def test_state_needs_the_owner_code(hub: Hub) -> None:
    client = await client_for(hub)
    try:
        assert (await client.get("/hub/api/state")).status == 401
        assert (await client.get("/hub/api/state", headers=EVENTS_AUTH)).status == 401
        state = await (await client.get("/hub/api/state", headers=AUTH)).json()
        assert state["voice"] == {"url": "https://pc.example", "token": "voice-code"}
        assert state["feed"] == [] and state["desk"] == []
    finally:
        await client.close()


async def test_page_is_public_but_has_no_secrets(hub: Hub) -> None:
    client = await client_for(hub)
    try:
        page = await client.get("/hub/")
        assert page.status == 200
        assert "voice-code" not in await page.text()
    finally:
        await client.close()


async def test_projects_post_events_with_their_own_code(hub: Hub, db: Database) -> None:
    client = await client_for(hub)
    try:
        event = {"source": "kalshibot", "title": "Made $1,000 today", "level": "alert"}
        assert (await client.post("/api/events", json=event)).status == 401
        assert (await client.post("/api/events", json=event, headers=EVENTS_AUTH)).status == 201
        assert (await client.post("/api/events", json={"title": "x"}, headers=AUTH)).status == 400
        [item] = await db.unseen_feed()
        assert (item.source, item.title, item.level) == ("kalshibot", "Made $1,000 today", "alert")
    finally:
        await client.close()


async def test_chat_presence_and_desk(hub: Hub, db: Database) -> None:
    brain = FakeBrain()
    client = await client_for(hub, brain)
    try:
        resp = await client.post("/hub/api/chat", json={"text": "status?"}, headers=AUTH)
        assert (await resp.json())["reply"] == "Certainly, sir: status?"
        resp = await client.post("/hub/api/presence", json={"event": "resume"}, headers=AUTH)
        assert (await resp.json())["greeted"] is True
        bad = await client.post("/hub/api/presence", json={"event": "x"}, headers=AUTH)
        assert bad.status == 400
        task = await db.add_desk_task("Renew the domain")
        assert (await client.post(f"/hub/api/desk/{task}/done", headers=AUTH)).status == 200
        assert (await client.post(f"/hub/api/desk/{task}/done", headers=AUTH)).status == 404
        assert (await client.post("/hub/api/wake-pc", headers=AUTH)).status == 503  # no MAC set
    finally:
        await client.close()


async def test_stream_delivers_live_updates(hub: Hub) -> None:
    client = await client_for(hub)
    try:
        resp = await client.get("/hub/api/stream", headers=AUTH)
        assert resp.headers["Content-Type"] == "text/event-stream"
        await resp.content.readline()  # ": connected"
        await resp.content.readline()
        await hub.post("JARVIS", "Disk nearly full", level="alert")
        line = await asyncio.wait_for(resp.content.readline(), 2)
        event = json.loads(line.decode().removeprefix("data: "))
        assert event["type"] == "feed" and event["item"]["title"] == "Disk nearly full"
        resp.close()
    finally:
        await client.close()


# --- Wake-on-LAN ------------------------------------------------------------------------


def test_magic_packet() -> None:
    packet = magic_packet("34-1B-22-86-3C-E6")
    assert packet[:6] == b"\xff" * 6
    assert packet[6:] == bytes.fromhex("341B22863CE6") * 16
    assert parse_mac("34:1b:22:86:3c:e6") == bytes.fromhex("341b22863ce6")
    with pytest.raises(ValueError):
        parse_mac("not-a-mac")


async def test_the_app_opening_greets_once(hub: Hub) -> None:
    assert (await hub.presence("launch") or "").startswith("Good ")
    assert await hub.presence("logon") is None  # sign-in and the app opening: one greeting


async def test_launch_greeting_goes_back_to_the_window_that_asked(hub: Hub) -> None:
    queue = hub.subscribe()  # e.g. the window that was just closed, not yet timed out
    assert await hub.presence("launch")
    assert queue.empty()
