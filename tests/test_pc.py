import asyncio
import dataclasses
import json
from collections.abc import AsyncIterator
from typing import Any

import aiohttp.test_utils as atu
import pytest
from aiohttp import web

from jarvis.pc import PCBridge, PCUnavailableError
from jarvis.skills import SkillContext
from jarvis.skills.base import NoParams, current_user_text
from jarvis.skills.builtin import pc as pc_skills
from jarvis.skills.builtin.pc import (
    ConfirmCommand,
    ListProjects,
    LookAtScreen,
    LookParams,
    OpenLink,
    OpenLinkParams,
    OpenProject,
    ProjectActionParams,
    ProposeCommand,
    RunParams,
    SaveShortcut,
    SaveShortcutParams,
    TrackParams,
    TrackProject,
)


class FakePC:
    """Plays the PC agent: records what it was asked and answers from a script."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def answer(self, op: str, params: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((op, params))
        if op == "projects":
            names = ["JARVIS", *params["include"]]
            blank = {"branch": "main", "uncommitted_files": 0, "last_commit": "", "running": []}
            return {"ok": True, "result": [{"name": n, **blank} for n in names]}
        if op == "screenshot":
            return {
                "ok": True,
                "result": {"app": "Code.exe", "title": "bot.py", "jpeg_b64": "aGk="},
            }
        if op == "running":
            return {
                "ok": True,
                "result": {"top_cpu": [{"pid": 42, "name": "python.exe"}], "top_ram": []},
            }
        if op in {"open_vscode", "stop", "run", "open_url", "open_app", "media"}:
            return {"ok": True, "result": f"did {op}"}
        return {"ok": False, "error": "nope"}


@pytest.fixture
async def link() -> AsyncIterator[tuple[PCBridge, FakePC]]:
    bridge, fake = PCBridge(), FakePC()

    async def serve(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await bridge.serve(ws)
        return ws

    app = web.Application()
    app.router.add_get("/pc", serve)
    client = atu.TestClient(atu.TestServer(app))
    await client.start_server()
    agent_ws = await client.ws_connect("/pc")

    async def agent() -> None:
        async for msg in agent_ws:
            req = json.loads(msg.data)
            await agent_ws.send_json({"id": req["id"], **fake.answer(req["op"], req["params"])})

    task = asyncio.create_task(agent())
    while not bridge.connected:  # noqa: ASYNC110 - the server side attaches a moment later
        await asyncio.sleep(0.01)
    try:
        yield bridge, fake
    finally:
        task.cancel()
        await client.close()


@pytest.fixture
def pc_ctx(ctx: SkillContext, link: tuple[PCBridge, FakePC]) -> SkillContext:
    async def vision(question: str, image: bytes) -> str:
        return f"saw {image!r}"

    pc_skills._pending.clear()
    return dataclasses.replace(ctx, pc=link[0], vision=vision)


async def test_bridge_when_the_pc_is_away() -> None:
    with pytest.raises(PCUnavailableError):
        await PCBridge().call("projects")


async def test_projects_skip_the_excluded_and_add_tracked(
    pc_ctx: SkillContext, link: tuple[PCBridge, FakePC]
) -> None:
    _, fake = link
    await ListProjects(pc_ctx).run(NoParams())
    assert fake.calls[-1] == (
        "projects", {"exclude": ["PC-Diagnostic", "PythonAssignment"], "include": []}
    )  # fmt: skip
    out = await TrackProject(pc_ctx).run(TrackParams(project="PC-Diagnostic"))
    assert "Now tracking PC-Diagnostic" in out
    assert fake.calls[-1][1] == {"exclude": ["PythonAssignment"], "include": ["PC-Diagnostic"]}


async def test_look_at_screen_sends_the_screenshot_to_the_vision_model(pc_ctx) -> None:
    out = await LookAtScreen(pc_ctx).run(LookParams(question="What error?"))
    assert "Code.exe - bot.py" in out and "saw b'hi'" in out


async def test_running_a_command_needs_sirs_next_message_to_be_yes(
    pc_ctx: SkillContext, link: tuple[PCBridge, FakePC]
) -> None:
    _, fake = link
    propose, confirm = ProposeCommand(pc_ctx), ConfirmCommand(pc_ctx)

    current_user_text.set("run the bot")
    out = await propose.run(RunParams(project="kalshi-bot", command="python bot.py"))
    assert "Not done yet" in out
    # The model jumping ahead in the same turn: refused.
    assert "hasn't answered" in await confirm.run(NoParams())
    assert not any(op == "run" for op, _ in fake.calls)

    current_user_text.set("hmm, actually no")
    assert "didn't say yes" in await confirm.run(NoParams())

    current_user_text.set("yeah go ahead")
    assert "did run" in await confirm.run(NoParams())
    assert fake.calls[-1][0] == "run" and fake.calls[-1][1]["command"] == "python bot.py"
    # Used up: a second yes doesn't repeat it.
    assert "Nothing is waiting" in await confirm.run(NoParams())


async def test_small_things_just_happen(
    pc_ctx: SkillContext, link: tuple[PCBridge, FakePC]
) -> None:
    _, fake = link
    current_user_text.set("open kalshi-bot in vs code")
    params = ProjectActionParams(action="open_vscode", project="kalshi-bot")
    assert await OpenProject(pc_ctx).run(params) == "did open_vscode"
    await OpenLink(pc_ctx).run(OpenLinkParams(target="youtube.com"))
    assert fake.calls[-1] == ("open_url", {"url": "https://youtube.com"})


async def test_shortcuts_open_discord_in_the_app(
    pc_ctx: SkillContext, link: tuple[PCBridge, FakePC]
) -> None:
    _, fake = link
    copied = "https://discord.com/channels/111/222"
    out = await SaveShortcut(pc_ctx).run(SaveShortcutParams(name="Squad chat", link=copied))
    assert "discord://-/channels/111/222" in out
    await OpenLink(pc_ctx).run(OpenLinkParams(target="squad chat"))
    assert fake.calls[-1] == ("open_url", {"url": "discord://-/channels/111/222"})
    out = await OpenLink(pc_ctx).run(OpenLinkParams(target="the group chat"))
    assert "No shortcut called 'the group chat'" in out


def test_projects_read_as_separate_plain_lines() -> None:
    text = pc_skills.describe_projects([
        {"name": "JARVIS", "branch": "main", "uncommitted_files": 0,
         "last_commit": "Hub (9 minutes ago)",
         "running": [{"name": "python.exe", "cpu": 2.0, "ram_mb": 300}] * 2},
        {"name": "kalshi-bot", "branch": "main", "uncommitted_files": 16,
         "last_commit": "filter markets (8 months ago)", "running": []},
    ])  # fmt: skip
    assert "- JARVIS: branch main; no uncommitted files; last commit: Hub (9 minutes ago); " \
        "running: 2 processes (python.exe x2), 4% CPU, 600 MB RAM." in text  # fmt: skip
    assert "- kalshi-bot: branch main; 16 uncommitted files; " \
        "last commit: filter markets (8 months ago); not running." in text  # fmt: skip
