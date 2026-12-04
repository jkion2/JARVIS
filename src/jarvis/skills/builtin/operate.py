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
import re
import time
from typing import Any

from pydantic import BaseModel, Field

from jarvis.lexicon import clean_names, names_from_elements, normalize, similarity
from jarvis.llm import ChatMessage, LLMUnavailableError, ToolSpec
from jarvis.pc import PCError, PCUnavailableError
from jarvis.skills import Skill, SkillContext

log = logging.getLogger(__name__)

MAX_STEPS = 10
MAX_SECONDS = 150
MAX_REPEATS = 2  # the same action twice in a row usually undoes it (Play, then Pause)
QUESTION = re.compile(
    r"^\s*(what|what's|whats|which|who|whose|is|are|was|do|does|did|how|when|where|tell me)\b",
    re.IGNORECASE,
)
LOOK_ONLY = {"focus", "list_controls", "look", "scroll", "done", "give_up"}
NUMBER = re.compile(r"^\[\d+\] ")

OPERATOR_PROMPT = """\
You operate sir's Windows PC to complete one task, one action per step, like a careful \
person using the mouse and keyboard. Each step shows the task, what you've done so far, \
and the controls of the window in front, numbered [n]. Call exactly one tool.

How to work:
- If the app isn't open, open_app it; if it's open but not in front, focus it.
- Use the numbered controls: click(n), or type(text, n, enter) into a search box or field.
- Search boxes are the fastest way to find anything (songs, people, channels, settings).
- After searching, click the result you want; for music, click its Play button.
- Discord, Slack or Teams: to open a DM, server or channel, use jump_to(app, name). \
Their "Search" boxes only search messages: never use them to open things.
- Keyboard shortcuts are fine.
- Spotify: to play a playlist, album or song, find it (search, or Your Library) and click \
its Play button (named like "Play <name>"); opening a page alone doesn't play it.
- Names may be misheard by speech-to-text ("All Reliable" can mean "Ol' reliable"). Follow \
the name hints; otherwise pick the closest match you can see.
- Play/pause/next/previous/volume for whatever is playing: use media(action).
- If what you need isn't in the list, scroll, or call list_controls with a filter word.
- Check the page headings and controls after each action: if they show the task is \
done, call done right away, with what to tell sir in a few words ("Playing Ol' reliable."). \
If it can't be done (not found, not allowed), call give_up with the reason.
- After each action you're told what changed on screen. A Play button turning into \
Pause means it's playing; a window title now naming what the task asked for (e.g. \
"@David - Discord" for David's DM) means it's open. Either way the task is done: call done. \
Never click the same control again after it worked (clicking Play twice pauses it).
- Never repeat an action that changed nothing; try something else or give up.
- Do exactly the task, nothing more: if it says not to do something, don't.
- If the task is a question ("what's playing?"), change nothing: read the controls (in \
Spotify the links after "Now playing view" are the song and artist), then answer with \
done(say=...).
- Stay on the task's path: don't open menus, settings or dialogs it doesn't need. If you \
can't find the thing within a few steps, give up and say what you saw.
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


# Apps with a "jump to anything" switcher: the shortcut, then type a name, then Enter.
JUMP_KEYS = {"discord": "ctrl+k", "slack": "ctrl+k", "teams": "ctrl+g"}

TOOLS = [
    _tool(
        "jump_to",
        "Discord/Slack/Teams: open a DM, server or channel by name (the fastest way).",
        app={"type": "string", "enum": sorted(JUMP_KEYS)},
        name={"type": "string"},
    ),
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
    _tool(
        "media",
        "Press a media key: play_pause, next, previous, volume_up, volume_down, mute.",
        action={
            "type": "string",
            "enum": ["play_pause", "next", "previous", "volume_up", "volume_down", "mute"],
        },
    ),
    _tool(
        "done",
        "The task is complete.",
        say={"type": "string", "description": "A few words for sir, e.g. 'Playing Ol' reliable.'"},
    ),
    _tool("give_up", "The task can't be done.", reason={"type": "string"}),
]


class OperateParams(BaseModel):
    task: str = Field(
        min_length=3,
        description="Sir's request as a task, with exactly the names he said (song, playlist, "
        "person, page), in the form 'Play <what sir named> in Spotify' or 'Open my Discord "
        "DM with <person sir named>'.",
    )
    may_send: bool = Field(
        False,
        description="True only if sir explicitly asked to send, post, invite, share, buy, "
        "delete or join something. Otherwise those buttons (and Enter in chat boxes) are "
        "refused.",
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
        # The window being worked in: the app the task names, else whatever is in front.
        app = next(
            (a for a in ("spotify", "discord", "slack", "teams") if a in params.task.lower()), ""
        )
        await self._learn_app_names(params.task)
        steps: list[str] = []
        last_view = ""
        last_actions: list[str] = []
        clicked = ""  # the name of the control just clicked, e.g. "Play Ol' reliable"
        rejected_done = False
        question = bool(QUESTION.match(params.task)) or params.task.rstrip().endswith("?")
        started = time.monotonic()
        for number in range(1, MAX_STEPS + 1):
            if time.monotonic() - started > MAX_SECONDS:
                return _report("Ran out of time", steps)
            view = await self._view(app)
            on_screen = await self._learn_names(view)
            hints = await self._hints(params.task, on_screen)
            if not steps and params.task.lower().startswith("play"):
                target = self._target(params.task, on_screen)
                if target and _playing(view, target):  # clicking Play now would pause it
                    return _report(f"Done: {target} is already playing, sir.", steps)
            if steps:
                steps[-1] += f" [{_changes(last_view, view)}]"
                started_playing = _now_playing(clicked, view)
                if started_playing:  # a small model doesn't reliably notice it succeeded
                    await self._remember_fix(params.task, started_playing)
                    return _report(f"Done: Playing {started_playing}.", steps)
            last_view = view
            prompt = (
                f"Task: {params.task}\n"
                + (f"Name hints: {hints}\n" if hints else "")
                + "\nDone so far:\n"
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
                say = str(args.get("say") or args.get("summary") or "Done, sir.")
                target = None if question else self._target(params.task, on_screen)
                if target and not _shows(view, target) and not rejected_done:
                    # It often claims success too early (or after clicking the wrong thing):
                    # make it check once against what's actually on screen.
                    rejected_done = True
                    steps.append(
                        f"{number}. done -> NOT CONFIRMED: '{target}' isn't in the window title, "
                        "page headings or a Pause button yet. Make it happen, or give_up."
                    )
                    continue
                if target and not _shows(view, target):
                    return _report(f"Couldn't confirm it: '{target}' isn't showing.", steps)
                if target:
                    await self._remember_fix(params.task, target)
                return _report(f"Done: {say}", steps)
            if call.name == "give_up":
                return _report(f"Couldn't do it: {args.get('reason', '')}", steps)
            if question and call.name not in LOOK_ONLY:
                steps.append(
                    f"{number}. {call.name} -> REFUSED: the task is a question; don't change "
                    "anything. Read the controls and answer with done(say=...)."
                )
                continue
            last_actions = [*last_actions, f"{call.name}{_short(args)}"][-MAX_REPEATS:]
            if len(last_actions) == MAX_REPEATS and len(set(last_actions)) == 1:
                window = next(
                    (ln for ln in view.splitlines() if ln.startswith("Window in front:")), ""
                )
                return _report(f"Stopped: kept repeating the same action. {window}", steps)
            clicked = _control_name(view, args.get("n")) if call.name == "click" else ""
            result, app = await self._act(call.name, args, app, params.may_send)
            steps.append(f"{number}. {call.name}({_short(args)}) -> {result}")
        return _report("Stopped after the step limit", steps)

    async def _view(self, app: str) -> str:
        try:
            seen = await self.ctx.pc.call("ui_elements", wait=30, app=app)  # type: ignore[union-attr]
        except (PCError, PCUnavailableError) as exc:
            if app and "No open window" in str(exc):
                return f"{app} isn't open: open it with open_app('{app}')."
            return f"Can't read the window: {exc}"
        note = "" if seen["allowed"] else " (OFF LIMITS: don't operate this window)"
        headings = "; ".join(seen.get("headings") or []) or "none"
        playing = _now_playing_line(seen["window"], seen["elements"])
        return (
            f"Window in front: {seen['window']}{note}\n"
            + (f"{playing}\n" if playing else "")
            + f"Page headings: {headings}\n"
            f"Other open windows: {', '.join(seen['other_windows']) or 'none'}\n"
            f"Controls:\n{seen['elements']}"
        )

    async def _act(
        self, name: str, args: dict[str, Any], app: str, may_send: bool = False
    ) -> tuple[str, str]:
        pc = self.ctx.pc
        assert pc is not None
        try:
            if name == "jump_to":
                target = str(args.get("app", "")).lower()
                if target not in JUMP_KEYS:
                    return f"jump_to works in {', '.join(sorted(JUMP_KEYS))}.", app
                wanted = str(args.get("name", ""))
                await pc.call("ui_focus", app=target)
                await pc.call("ui_keys", keys="esc")  # close any switcher/dialog left open
                await asyncio.sleep(0.3)
                await pc.call("ui_keys", keys=JUMP_KEYS[target])
                await asyncio.sleep(0.6)
                await pc.call("ui_type", text=wanted)
                await asyncio.sleep(1.2)  # let the matches appear
                # Enter opens the highlighted match; the agent refuses it if focus is a chat box.
                await pc.call("ui_keys", keys="enter")
                await asyncio.sleep(1.2)
                seen = await pc.call("ui_elements", wait=30, app=target)
                if normalize(wanted) in normalize(seen["window"]):
                    return f"Opened {wanted}: the window is now {seen['window']}.", target
                return (
                    f"Jumped, but the window is {seen['window']}, not {wanted!r}. Check the name "
                    "(maybe it's spelled differently) or click it in the list.",
                    target,
                )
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
                    may_send=may_send,
                )
            elif name == "type":
                n = args.get("n")
                result = await pc.call(
                    "ui_type",
                    text=str(args.get("text", "")),
                    element_id=int(n) if n else None,
                    enter=bool(args.get("enter")),
                    may_send=may_send,
                )
            elif name == "keys":
                result = await pc.call("ui_keys", keys=str(args.get("keys", "")), may_send=may_send)
            elif name == "media":
                result = await pc.call("media", action=str(args.get("action", "play_pause")))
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

    async def _learn_names(self, view: str) -> list[str]:
        """Names on screen (playlists, servers, people); remembered for next time."""
        names = names_from_elements(view) if "OFF LIMITS" not in view else []
        if names and self.ctx.lexicon:
            await self.ctx.lexicon.add_names(names)
        return names

    async def _learn_app_names(self, task: str) -> None:
        """Before a Spotify/Discord task, read that app's lists (servers, playlists) so a
        misheard name can be matched to a real one."""
        if self.ctx.lexicon is None or self.ctx.pc is None:
            return
        for app in ("spotify", "discord", "slack"):
            if app in task.lower():
                try:
                    listed = await self.ctx.pc.call("ui_names", wait=30, app=app)
                except (PCError, PCUnavailableError):
                    continue
                await self.ctx.lexicon.add_names(clean_names(listed))

    async def _hints(self, task: str, on_screen: list[str]) -> str:
        if self.ctx.lexicon is None:
            return ""
        return await self.ctx.lexicon.hint(task, extra=on_screen)

    def _target(self, task: str, on_screen: list[str]) -> str | None:
        """The name the task is about, if it's one JARVIS can see or knows: exact first,
        then the closest misheard match. None = can't tell (then "done" isn't checked)."""
        t = normalize(task)
        exact = [n for n in on_screen if len(normalize(n)) > 3 and normalize(n) in t]
        if exact:
            return max(exact, key=len)
        best = max(
            (
                (similarity(" ".join(t.split()[i : i + size]), n), n)
                for n in on_screen
                for size in (1, 2, 3, 4)
                for i in range(len(t.split()) - size + 1)
            ),
            default=(0.0, ""),
        )
        return best[1] if best[0] >= 0.8 else None

    async def _remember_fix(self, task: str, name: str) -> None:
        """It worked: if the task said the name differently (misheard), learn that."""
        if self.ctx.lexicon is None or normalize(name) in normalize(task):
            return
        matches = await self.ctx.lexicon.resolve(task, extra=[name])
        for phrase, real in matches:
            if real == name:
                await self.ctx.lexicon.learn(phrase, name)
                log.info("Learned: '%s' means '%s'", phrase, name)

    async def _look(self, question: str) -> str:
        if self.ctx.vision is None:
            return "No vision model."
        import base64

        shot = await self.ctx.pc.call("screenshot", wait=15)  # type: ignore[union-attr]
        return await self.ctx.vision(question, base64.b64decode(shot["jpeg_b64"]))


def _now_playing_line(window: str, elements: str) -> str:
    """Spotify: "Playing: <song>, from <playlist>." when music is on, worked out from its
    window title ("Artist - Song" while playing) and the playlist's Pause button."""
    if "(spotify.exe)" not in window:
        return ""
    sources = [
        m.group(1)
        for m in re.finditer(r"^\[\d+\] \w+: Pause (.+)$", elements, re.M)
        if not m.group(1).startswith(("Pause", "Smart"))
    ]
    title = window.removesuffix(" (spotify.exe)")
    song = title if " - " in title and not title.startswith("Spotify") else ""
    if not song and not sources:
        return "Playing: nothing (Spotify is paused)."
    return f"Playing: {song or 'something'}" + (f", from {sources[0]}" if sources else "") + "."


def _playing(view: str, name: str) -> bool:
    """A Pause button for `name` means it's playing right now."""
    wanted = normalize(name)
    return any(
        re.match(r"^\[\d+\] \w+: Pause ", line) and wanted in normalize(line)
        for line in view.splitlines()
    )


def _shows(view: str, name: str) -> bool:
    """Does the screen confirm `name`: window title, a heading, or a Pause button for it?"""
    wanted = normalize(name)
    for line in view.splitlines():
        if (
            line.startswith(("Window in front:", "Page headings:"))
            or re.match(r"^\[\d+\] \w+: Pause ", line)
        ) and wanted in normalize(line):
            return True
    return False


def _control_name(view: str, n: Any) -> str:
    match = re.search(rf"^\[{int(n)}\] \w+: (.+)$", view, re.M) if str(n).isdigit() else None
    return match.group(1) if match else ""


def _now_playing(clicked: str, view: str) -> str | None:
    """It clicked "Play X" and now there's "Pause X": X is playing, the task is done."""
    if not clicked.startswith("Play "):
        return None
    name = clicked.removeprefix("Play ")
    return name if re.search(rf"^\[\d+\] \w+: Pause {re.escape(name)}$", view, re.M) else None


def _changes(before: str, after: str) -> str:
    """What an action changed, by control names (numbers shift as the list changes)."""
    if before == after:
        return "nothing changed on screen"

    def window(view: str) -> str:
        return next((ln for ln in view.splitlines() if ln.startswith("Window in front:")), "")

    title = ""
    if window(before) != window(after):
        title = "window now: " + window(after).removeprefix("Window in front: ") + "; "

    def names(view: str) -> list[str]:
        return [NUMBER.sub("", line) for line in view.splitlines() if NUMBER.match(line)]

    old, new = names(before), names(after)
    added = [n for n in new if n not in set(old)][:5]
    gone = [n for n in old if n not in set(new)][:5]
    heading_line = next((ln for ln in after.splitlines() if ln.startswith("Page headings")), "")
    parts = [f"+ {n}" for n in added] + [f"- {n}" for n in gone]
    if not parts:
        return "screen changed: " + title + (heading_line or "same controls")
    return "screen changed: " + title + "; ".join(parts)


def _short(args: dict[str, Any]) -> str:
    return json.dumps(args, ensure_ascii=False)[:120]


def _report(outcome: str, steps: list[str]) -> str:
    """Done: just the outcome (sir wants it done, not narrated). Otherwise the last steps,
    so the brain can say briefly what went wrong."""
    if outcome.startswith("Done"):
        return outcome
    trail = "\n".join(steps[-6:]) or "(no steps)"
    return f"{outcome}\nLast steps:\n{trail}"
