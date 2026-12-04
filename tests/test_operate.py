"""operate_pc: the look -> act loop, with a scripted model and a scripted PC."""

import dataclasses
from typing import Any

import pytest

from jarvis.llm import ChatMessage
from jarvis.llm.base import ToolCall
from jarvis.pc import PCError
from jarvis.skills import SkillContext
from jarvis.skills.builtin.operate import OperateParams, OperatePC
from tests.conftest import FakeLLM


class ScriptedPC:
    connected = True

    def __init__(self, screens: list[str]) -> None:
        self.screens = screens
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, op: str, wait: int = 20, **params: Any) -> Any:
        self.calls.append((op, params))
        if op == "ui_elements":
            screen = self.screens[0] if len(self.screens) == 1 else self.screens.pop(0)
            return {
                "window": "Spotify Premium (spotify.exe)", "allowed": True,
                "headings": [], "elements": screen, "other_windows": [],
            }  # fmt: skip
        if op == "ui_click" and params["element_id"] == 99:
            raise PCError("No element [99]")
        return f"did {op}"


def step(tool: str, /, **args: Any) -> ChatMessage:
    return ChatMessage(role="assistant", content="", tool_calls=[ToolCall(tool, args)])


def operator(ctx: SkillContext, pc: ScriptedPC, script: list[ChatMessage]) -> OperatePC:
    return OperatePC(dataclasses.replace(ctx, pc=pc, llm=FakeLLM(script)))  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    async def instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr("jarvis.skills.builtin.operate.asyncio.sleep", instant)


async def test_searches_clicks_and_reports_done(ctx: SkillContext) -> None:
    pc = ScriptedPC(
        ["[1] Button: Search\n[2] ComboBox: What do you want to play?", "[1] Button: Play"]
    )
    skill = operator(ctx, pc, [
        step("type", text="Un Verano Sin Ti", n=2, enter=True),
        step("click", n=1),
        step("done", summary="Playing Un Verano Sin Ti."),
    ])  # fmt: skip
    out = await skill.run(OperateParams(task="Play Un Verano Sin Ti in Spotify"))
    assert out.startswith("Done: Playing Un Verano Sin Ti.")
    acts = [(op, p) for op, p in pc.calls if op != "ui_elements"]
    assert acts == [
        (
            "ui_type",
            {"text": "Un Verano Sin Ti", "element_id": 2, "enter": True, "may_send": False},
        ),
        ("ui_click", {"element_id": 1, "double": False, "right": False, "may_send": False}),
    ]


async def test_failures_and_no_change_are_shown_to_the_model(ctx: SkillContext) -> None:
    pc = ScriptedPC(["[1] Button: Home"])
    llm_script = [step("click", n=99), step("click", n=1), step("give_up", reason="not there")]
    skill = operator(ctx, pc, llm_script)
    out = await skill.run(OperateParams(task="Open my Liked Songs"))
    assert out.startswith("Couldn't do it: not there")
    assert "failed: No element [99]" in out
    last_prompt = skill.ctx.llm.calls[-1][0][-1].content  # type: ignore[union-attr]
    assert "Step 3 of" in last_prompt and "[nothing changed on screen]" in last_prompt


async def test_needs_the_pc(ctx: SkillContext) -> None:
    pc = ScriptedPC([""])
    pc.connected = False
    out = await operator(ctx, pc, []).run(OperateParams(task="Open Discord"))
    assert "isn't connected" in out


async def test_clicking_play_is_done_when_it_turns_to_pause(ctx: SkillContext) -> None:
    pc = ScriptedPC(["[1] Button: Play Ol' reliable", "[7] Button: Pause Ol' reliable"])
    skill = operator(ctx, pc, [step("click", n=1)])  # the model never says done itself
    out = await skill.run(OperateParams(task="Play Ol' reliable"))
    assert out.startswith("Done: Playing Ol' reliable.")
    assert len([c for c in pc.calls if c[0] == "ui_click"]) == 1


async def test_shows_what_changed_and_stops_repeating(ctx: SkillContext) -> None:
    pc = ScriptedPC(["[1] Button: Home\n[2] Button: Search", "[1] Button: Home\n[3] Button: Back"])
    skill = operator(ctx, pc, [step("click", n=2)] * 3)
    out = await skill.run(OperateParams(task="Find something"))
    assert out.startswith("Stopped: kept repeating")
    prompt = skill.ctx.llm.calls[1][0][-1].content  # type: ignore[union-attr]
    assert "+ Button: Back; - Button: Search" in prompt
    assert len([c for c in pc.calls if c[0] == "ui_click"]) == 1  # the repeat is refused


async def test_jump_to_uses_the_apps_switcher(ctx: SkillContext) -> None:
    pc = ScriptedPC(["[1] Button: Inbox"])
    skill = operator(ctx, pc, [step("jump_to", app="discord", name="valorshit"), step("done")])
    await skill.run(OperateParams(task="Open the valorshit server in Discord"))
    acts = [(op, p) for op, p in pc.calls if op != "ui_elements"]
    assert acts == [
        ("ui_focus", {"app": "discord"}),
        ("ui_keys", {"keys": "esc"}),
        ("ui_keys", {"keys": "ctrl+k"}),
        ("ui_type", {"text": "valorshit"}),
        ("ui_keys", {"keys": "enter"}),
    ]


async def test_questions_only_look(ctx: SkillContext) -> None:
    pc = ScriptedPC(["[25] Button: Now playing view\n[26] Hyperlink: Me Porto Bonito"])
    skill = operator(ctx, pc, [step("click", n=26), step("done", say="Me Porto Bonito, sir.")])
    out = await skill.run(OperateParams(task="What's playing on Spotify?"))
    assert out == "Done: Me Porto Bonito, sir."
    assert not [c for c in pc.calls if c[0] == "ui_click"]  # the click was refused
