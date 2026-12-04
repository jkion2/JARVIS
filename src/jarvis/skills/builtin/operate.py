"""operate_pc: JARVIS uses sir's PC like a person, in any app, with no per-app setup.

A small loop: look at the window's controls (Windows UI Automation, via the PC agent),
pick one action, do it, look again, until the task is done or it gives up. Each step is a
fresh, short prompt (the task, the steps so far, what's on screen now), so a 9B model stays
on track. The PC agent's guardrails apply to every step: no code editors, terminals,
password managers or password fields.
"""

import asyncio
import json
import logging
import time
from typing import Any

from pydantic import BaseModel, Field

from jarvis.llm import ChatMessage, LLMUnavailableError, ToolSpec
from jarvis.pc import PCError, PCUnavailableError
from jarvis.skills import Skill, SkillContext

log = logging.getLogger(__name__)

MAX_STEPS = 15
MAX_SECONDS = 150

OPERATOR_PROMPT = """\
You operate sir's Windows PC to complete one task, one action per step, like a careful \
person using the mouse and keyboard. Each step shows the task, what you've done so far, \
and the controls of the window in front, numbered [n]. Call exactly one tool.

How to work:
- If the app isn't open, open_app it; if it's open but not in front, focus it.
- Use the numbered controls: click(n), or type(text, n, enter) into a search box or field.
- Search boxes are the fastest way to find anything (songs, people, channels, settings).
- After searching, click the result you want; for music, click its Play button.
- Keyboard shortcuts are fine (e.g. ctrl+k in Discord jumps to a person or channel).
- If what you need isn't in the list, scroll, or call list_controls with a filter word.
- Check the page headings and controls after each action: if they show the task is \
done, call done right away with a short summary for sir. If it can't be done (not \
found, not allowed), call give_up with the reason.
- Never repeat an action that changed nothing; try something else or give up.
- Do exactly the task, nothing more: if it says not to do something, don't.
- Never touch code editors, terminals or password fields; never send messages or buy \
anything unless the task explicitly says to.
"""


def _tool(tool_name: str, description: str, /, **props: Any) -> ToolSpec:
    required = [k for k, v in props.items() if not v.pop("optional", False)]
    return ToolSpec(
        name=tool_name,
        description=description,
        parameters={"type": "object", "properties": props, "required": required},
    )


TOOLS = [
    _tool("open_app", "Open an app by name (Start menu).", name={"type": "string"}),
    _tool("focus", "Bring an open app's window to the front.", app={"type": "string"}),
    _tool("open_link", "Open a web address or app link.", url={"type": "string"}),
    _tool(
        "click",
        "Click control [n].",
        n={"type": "integer"},
        double={"type": "boolean", "optional": True},
        right={"type": "boolean", "optional": True},
    ),  # fmt: skip
    _tool(
        "type",
        "Type text, into control [n] if given; enter=true presses Enter after.",
        text={"type": "string"},
        n={"type": "integer", "optional": True},
        enter={"type": "boolean", "optional": True},
    ),  # fmt: skip
    _tool(
        "keys", "Press a key or shortcut, e.g. 'enter', 'esc', 'ctrl+k'.", keys={"type": "string"}
    ),
    _tool(
        "scroll",
        "Scroll the window.",
        direction={"type": "string", "enum": ["up", "down"]},
    ),  # fmt: skip
    _tool(
        "list_controls",
        "List another window's controls, or only those containing a word.",
        app={"type": "string", "optional": True},
        filter={"type": "string", "optional": True},
    ),  # fmt: skip
    _tool(
        "look",
        "Look at the screen (a picture) and answer a question about it.",
        question={"type": "string"},
    ),  # fmt: skip
    _tool("done", "The task is complete.", summary={"type": "string"}),
    _tool("give_up", "The task can't be done.", reason={"type": "string"}),
]


class OperateParams(BaseModel):
    task: str = Field(
        min_length=3,
        description="What to do on the PC, in plain words with the details, e.g. 'Play Bad "
        "Bunny's album Un Verano Sin Ti in Spotify' or 'Open my Discord DMs with David'.",
    )


class OperatePC(Skill):
    name = "operate_pc"
    description = (
        "Do something on sir's PC by operating its apps yourself (clicking, typing, "
        "searching), in any app: play music in Spotify, open a chat in Discord, change a "
        "setting, use a website's buttons. Use when no other tool does it directly. Takes "
        "a few seconds per step; it can't touch code editors, terminals or passwords."
    )
    Params = OperateParams

    @classmethod
    def is_enabled(cls, ctx: SkillContext) -> bool:
        return ctx.pc is not None and ctx.llm is not None

    async def run(self, params: OperateParams) -> str:
        assert self.ctx.pc is not None and self.ctx.llm is not None
        if not self.ctx.pc.connected:
            return "The PC isn't connected (asleep, off, or JARVIS isn't open there)."
        app = ""  # the window being worked in ("" = whatever is in front)
        steps: list[str] = []
        last_view = ""
        started = time.monotonic()
        for number in range(1, MAX_STEPS + 1):
            if time.monotonic() - started > MAX_SECONDS:
                return _report("Ran out of time", steps)
            view = await self._view(app)
            if steps and view == last_view:
                steps[-1] += " [nothing changed on screen]"
            last_view = view
            prompt = (
                f"Task: {params.task}\n\nDone so far:\n"
                + ("\n".join(steps) or "(nothing yet)")
                + f"\n\nStep {number} of at most {MAX_STEPS}. {view}"
            )
            try:
                reply = await self.ctx.llm.chat(
                    [
                        ChatMessage(role="system", content=OPERATOR_PROMPT),
                        ChatMessage(role="user", content=prompt),
                    ],
                    TOOLS,
                )
            except LLMUnavailableError:
                return "My language model is offline, so I can't operate the PC right now."
            calls = reply.message.tool_calls
            if not calls:
                return _report(reply.message.content.strip() or "Stopped", steps)
            call = calls[0]
            args = dict(call.arguments)
            log.info("operate_pc step %d: %s(%s)", number, call.name, args)
            if call.name == "done":
                return _report(f"Done: {args.get('summary', '')}", steps)
            if call.name == "give_up":
                return _report(f"Couldn't do it: {args.get('reason', '')}", steps)
            result, app = await self._act(call.name, args, app)
            steps.append(f"{number}. {call.name}({_short(args)}) -> {result}")
        return _report("Stopped after the step limit", steps)

    async def _view(self, app: str) -> str:
        try:
            seen = await self.ctx.pc.call("ui_elements", wait=30, app=app)  # type: ignore[union-attr]
        except (PCError, PCUnavailableError) as exc:
            return f"Can't read the window: {exc}"
        note = "" if seen["allowed"] else " (OFF LIMITS: don't operate this window)"
        headings = "; ".join(seen.get("headings") or []) or "none"
        return (
            f"Window in front: {seen['window']}{note}\n"
            f"Page headings: {headings}\n"
            f"Other open windows: {', '.join(seen['other_windows']) or 'none'}\n"
            f"Controls:\n{seen['elements']}"
        )

    async def _act(self, name: str, args: dict[str, Any], app: str) -> tuple[str, str]:
        pc = self.ctx.pc
        assert pc is not None
        try:
            if name == "open_app":
                result = await pc.call("open_app", name=str(args.get("name", "")))
                await asyncio.sleep(3)  # let it start
                return result, str(args.get("name", ""))
            if name == "focus":
                return await pc.call("ui_focus", app=str(args.get("app", ""))), str(args["app"])
            if name == "open_link":
                result = await pc.call("open_url", url=str(args.get("url", "")))
                await asyncio.sleep(2)
                return result, ""
            if name == "click":
                result = await pc.call(
                    "ui_click",
                    element_id=int(args["n"]),
                    double=bool(args.get("double")),
                    right=bool(args.get("right")),
                )
            elif name == "type":
                n = args.get("n")
                result = await pc.call(
                    "ui_type",
                    text=str(args.get("text", "")),
                    element_id=int(n) if n else None,
                    enter=bool(args.get("enter")),
                )
            elif name == "keys":
                result = await pc.call("ui_keys", keys=str(args.get("keys", "")))
            elif name == "scroll":
                result = await pc.call("ui_scroll", direction=str(args.get("direction", "down")))
            elif name == "list_controls":
                seen = await pc.call(
                    "ui_elements", wait=30, app=str(args.get("app") or app),
                    filter=str(args.get("filter") or ""),
                )  # fmt: skip
                return f"{seen['window']}:\n{seen['elements']}", str(args.get("app") or app)
            elif name == "look":
                result = await self._look(str(args.get("question", "What's on screen?")))
            else:
                result = f"Unknown action {name}."
            await asyncio.sleep(0.8)  # let the app react before looking again
            return result, app
        except (PCError, PCUnavailableError) as exc:
            return f"failed: {exc}", app
        except (KeyError, ValueError, TypeError) as exc:
            return f"bad arguments: {exc}", app

    async def _look(self, question: str) -> str:
        if self.ctx.vision is None:
            return "No vision model."
        import base64

        shot = await self.ctx.pc.call("screenshot", wait=15)  # type: ignore[union-attr]
        return await self.ctx.vision(question, base64.b64decode(shot["jpeg_b64"]))


def _short(args: dict[str, Any]) -> str:
    return json.dumps(args, ensure_ascii=False)[:120]


def _report(outcome: str, steps: list[str]) -> str:
    trail = "\n".join(steps[-8:]) or "(no steps)"
    return f"{outcome}\nSteps taken:\n{trail}"
