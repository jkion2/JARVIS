import aiohttp.test_utils as atu
import httpx

from jarvis.brain_api import BrainAPI
from jarvis.llm import LLMUnavailableError
from tests.conftest import OWNER


class FakeLLM:
    def __init__(self) -> None:
        self.warmed = 0

    async def chat(self, messages, tools):
        self.warmed += 1


class FakeBrain:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[tuple[int, str, bool]] = []
        self.fail = fail
        self.llm = FakeLLM()

    async def respond(self, user_id: int, text: str, *, spoken: bool = False) -> str:
        if self.fail:
            raise LLMUnavailableError("down")
        self.calls.append((user_id, text, spoken))
        return f"echo: {text}"


async def client_for(brain: FakeBrain) -> atu.TestClient:
    api = BrainAPI(brain, OWNER, token="t0ken")  # type: ignore[arg-type]
    client = atu.TestClient(atu.TestServer(api.app()))
    await client.start_server()
    return client


AUTH = {"Authorization": "Bearer t0ken"}


async def test_respond_as_owner_in_spoken_mode() -> None:
    brain = FakeBrain()
    client = await client_for(brain)
    try:
        resp = await client.post("/respond", json={"text": "hi", "spoken": True}, headers=AUTH)
        assert resp.status == 200 and await resp.json() == {"reply": "echo: hi"}
        assert brain.calls == [(OWNER, "hi", True)]
    finally:
        await client.close()


async def test_rejects_missing_or_wrong_token() -> None:
    brain = FakeBrain()
    client = await client_for(brain)
    try:
        assert (await client.post("/respond", json={"text": "hi"})).status == 401
        bad = {"Authorization": "Bearer nope"}
        assert (await client.post("/respond", json={"text": "hi"}, headers=bad)).status == 401
        assert brain.calls == []
    finally:
        await client.close()


async def test_bad_request_and_llm_offline() -> None:
    client = await client_for(FakeBrain(fail=True))
    try:
        assert (await client.post("/respond", json={}, headers=AUTH)).status == 400
        assert (await client.post("/respond", json={"text": "hi"}, headers=AUTH)).status == 503
    finally:
        await client.close()


async def test_voice_side_handles_unreachable_and_offline_brain() -> None:
    from jarvis.voice.__main__ import OFFLINE, UNREACHABLE, remote_brain

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["Authorization"] == "Bearer t0ken"
        if b"offline" in req.content:
            return httpx.Response(503)
        if b"unreachable" in req.content:
            raise httpx.ConnectError("no route")
        return httpx.Response(200, json={"reply": "ok"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        respond = remote_brain(http, "https://laptop.example/", "t0ken")
        assert await respond("hello") == "ok"
        assert await respond("offline") == OFFLINE
        assert await respond("unreachable") == UNREACHABLE


async def test_warmup_loads_the_llm() -> None:
    import asyncio

    brain = FakeBrain()
    client = await client_for(brain)
    try:
        assert (await client.post("/warmup")).status == 401
        assert (await client.post("/warmup", headers=AUTH)).status == 202
        await asyncio.sleep(0)
        assert brain.llm.warmed == 1
    finally:
        await client.close()
