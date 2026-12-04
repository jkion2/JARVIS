"""Sir's PC: projects, what's running, the screen, and actions that need a yes.

The work happens on the PC (jarvis.pc.agent, inside the JARVIS app), reached through the
hub's PC link. Projects are the git repos in Documents, minus the ones sir excluded, plus
any sir asked to track.

Small things (opening links, apps and projects, media keys, stopping a program) just happen.
Running a command could change code or data, so it's two-step, enforced here and not left
to the model: propose_command only proposes; confirm_command runs it, and only if sir's
*next* message is a plain yes.
"""

import base64
import json
import re
import time
from collections import Counter
from typing import Any, Literal

from pydantic import BaseModel, Field

from jarvis.pc import PCBridge, PCError, PCUnavailableError
from jarvis.skills import NoParams, Skill, SkillContext
from jarvis.skills.base import current_user_text

EXCLUDE_KEY = "pc_projects_exclude"
INCLUDE_KEY = "pc_projects_include"
DEFAULT_EXCLUDE = ["PC-Diagnostic", "PythonAssignment"]
PROPOSAL_SECONDS = 300
YES = re.compile(
    r"\b(yes|yeah|yep|yup|sure|do it|go ahead|go for it|confirm(ed)?|please do|ok(ay)?|"
    r"affirmative|absolutely|sounds good|make it so)\b",
    re.IGNORECASE,
)
NO = re.compile(r"\b(no|nope|don'?t|do not|cancel|never ?mind|wait|hold on|not yet)\b", re.I)

# The one action awaiting sir's yes (JARVIS has one owner, so one slot is enough).
_pending: dict[str, Any] = {}


def _compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def running_summary(procs: list[dict[str, Any]]) -> str:
    """'not running', or a count, the main program names, and total CPU/RAM."""
    if not procs:
        return "not running"
    names = Counter(p["name"] for p in procs).most_common(4)
    named = ", ".join(f"{n} x{c}" if c > 1 else n for n, c in names)
    cpu = sum(p["cpu"] for p in procs)
    ram = sum(p["ram_mb"] for p in procs)
    return f"running: {len(procs)} processes ({named}), {cpu:.0f}% CPU, {ram} MB RAM"


def describe_projects(projects: list[dict[str, Any]]) -> str:
    if not projects:
        return "No projects found in Documents."
    lines = []
    for p in projects:
        changes = p["uncommitted_files"]
        lines.append(
            f"- {p['name']}: branch {p['branch'] or '?'}; "
            f"{changes or 'no'} uncommitted file{'' if changes == 1 else 's'}; "
            f"last commit: {p['last_commit'] or 'none'}; {running_summary(p['running'])}."
        )
    return "Sir's projects (each line is a separate project):\n" + "\n".join(lines)


class PCSkill(Skill):
    @classmethod
    def is_enabled(cls, ctx: SkillContext) -> bool:
        return ctx.pc is not None

    @property
    def pc(self) -> PCBridge:
        assert self.ctx.pc is not None
        return self.ctx.pc

    async def scope(self) -> dict[str, list[str]]:
        exclude = await self.ctx.db.kv_get(EXCLUDE_KEY)
        include = await self.ctx.db.kv_get(INCLUDE_KEY)
        return {
            "exclude": json.loads(exclude) if exclude else list(DEFAULT_EXCLUDE),
            "include": json.loads(include) if include else [],
        }

    async def ask(self, op: str, *, projects: bool = False, wait: float = 20, **params: Any):
        """Call the PC; returns (result, None) or (None, an explanation for the model)."""
        if projects:
            params.update(await self.scope())
        try:
            return await self.pc.call(op, wait=wait, **params), None
        except PCUnavailableError as exc:
            return None, f"{exc} Tell sir you can't reach the PC right now."
        except PCError as exc:
            return None, f"The PC said: {exc}"


class ListProjects(PCSkill):
    name = "list_projects"
    description = (
        "Sir's projects on the PC (git repos): branch, uncommitted changes, last commit, and "
        "whether each is running now with its CPU/RAM use. For 'what am I working on', "
        "'how are my projects', 'is kalshi-bot running'."
    )
    Params = NoParams

    async def run(self, params: NoParams) -> str:
        result, error = await self.ask("projects", projects=True)
        return error or describe_projects(result)


class ProjectParams(BaseModel):
    project: str = Field(min_length=1, description="Project name, e.g. 'kalshi-bot'.")


class ProjectDetails(PCSkill):
    name = "project_details"
    description = (
        "One project in depth: git status, recent commits, top-level files, the start of its "
        "README, and its running processes."
    )
    Params = ProjectParams

    async def run(self, params: ProjectParams) -> str:
        result, error = await self.ask("project", projects=True, name=params.project)
        if error:
            return error
        result["running"] = running_summary(result["running"])
        return _compact(result)


class ListFilesParams(ProjectParams):
    path: str = Field(".", description="Folder inside the project, relative; '.' is the top.")


class ListProjectFiles(PCSkill):
    name = "list_project_files"
    description = "List the files and folders in a folder of one of sir's projects."
    Params = ListFilesParams

    async def run(self, params: ListFilesParams) -> str:
        result, error = await self.ask(
            "list_dir", projects=True, name=params.project, path=params.path
        )
        return error or _compact(result)


class ReadFileParams(ProjectParams):
    path: str = Field(min_length=1, description="File path inside the project, e.g. 'bot.py'.")


class ReadProjectFile(PCSkill):
    name = "read_project_file"
    description = (
        "Read a text file (code, logs, config) from one of sir's projects. Secrets such as "
        ".env files and keys are refused."
    )
    Params = ReadFileParams

    async def run(self, params: ReadFileParams) -> str:
        result, error = await self.ask(
            "read_file", projects=True, name=params.project, path=params.path
        )
        if error:
            return error
        note = " (truncated)" if result["truncated"] else ""
        return f"{result['path']}{note}:\n{result['text']}"


class WhatsRunning(PCSkill):
    name = "whats_running"
    description = "What's using the PC right now: CPU, RAM and GPU totals and the busiest programs."
    Params = NoParams

    async def run(self, params: NoParams) -> str:
        result, error = await self.ask("running")
        return error or _compact(result)


class LookParams(BaseModel):
    question: str = Field(
        min_length=1,
        description="What to find out from the screen, e.g. 'What error is shown?' or "
        "'Describe what sir is looking at.'",
    )


class LookAtScreen(PCSkill):
    name = "look_at_screen"
    description = (
        "Look at sir's whole screen, every monitor (a screenshot, read by the vision model, "
        "then discarded). Only when sir's latest message asks about their screen or "
        "something in front of them ('look at this', 'what's this error', 'what's on my "
        "screen'); never on your own."
    )
    Params = LookParams

    @classmethod
    def is_enabled(cls, ctx: SkillContext) -> bool:
        return ctx.pc is not None and ctx.vision is not None

    async def run(self, params: LookParams) -> str:
        shot, error = await self.ask("screenshot", wait=15)
        if error:
            return error
        assert self.ctx.vision is not None
        image = base64.b64decode(shot["jpeg_b64"])
        prompt = (
            f"This is a screenshot of all of sir's monitors; the window sir is using is "
            f"{shot['app']} ({shot['title']}). {params.question} Be specific: quote error "
            "messages, file names and numbers."
        )
        seen = await self.ctx.vision(prompt, image)
        return (
            f"Sir's active window: {shot['app']} - {shot['title']}\nOn screen: {seen}\n"
            "(Use this to answer sir's question; don't narrate the whole screen.)"
        )


class TrackParams(BaseModel):
    project: str = Field(
        min_length=1,
        description="A folder name in Documents (e.g. 'PC-Diagnostic') or a full path.",
    )


class TrackProject(PCSkill):
    name = "track_project"
    description = "Start keeping an eye on a project folder sir names ('track kalshi-bot')."
    Params = TrackParams

    async def run(self, params: TrackParams) -> str:
        scope = await self.scope()
        name = params.project.strip()
        leaf = re.split(r"[\\/]", name.rstrip("\\/"))[-1].lower()
        scope["exclude"] = [e for e in scope["exclude"] if e.lower() != leaf]
        if not any(i.lower() == name.lower() for i in scope["include"]):
            scope["include"].append(name)
        await self.ctx.db.kv_set(EXCLUDE_KEY, json.dumps(scope["exclude"]))
        await self.ctx.db.kv_set(INCLUDE_KEY, json.dumps(scope["include"]))
        result, error = await self.ask("projects", projects=True)
        if error:
            return f"Saved; I'll track {name} (couldn't check it now: {error})"
        names = [p["name"] for p in result]
        if not any(n.lower() == leaf for n in names):
            return f"Saved, but I can't find a folder {name!r} on the PC. Projects: {names}"
        return f"Now tracking {name}. Projects: {names}"


class UntrackProject(PCSkill):
    name = "untrack_project"
    description = "Stop keeping an eye on one of sir's projects."
    Params = TrackParams

    async def run(self, params: TrackParams) -> str:
        scope = await self.scope()
        name = params.project.strip()
        scope["include"] = [i for i in scope["include"] if i.lower() != name.lower()]
        if not any(e.lower() == name.lower() for e in scope["exclude"]):
            scope["exclude"].append(name)
        await self.ctx.db.kv_set(EXCLUDE_KEY, json.dumps(scope["exclude"]))
        await self.ctx.db.kv_set(INCLUDE_KEY, json.dumps(scope["include"]))
        return f"No longer tracking {name}."


# --- doing things on the PC --------------------------------------------------------------------
# Sir's rule: small things just happen; anything that could change code or sensitive data
# (running a command) waits for a yes, checked here in code rather than left to the model.

SHORTCUTS_KEY = "pc_shortcuts"


class ProjectActionParams(BaseModel):
    action: Literal["open_vscode", "open_folder"] = Field(
        description="open_vscode: open the project in VS Code. open_folder: in File Explorer."
    )
    project: str = Field(min_length=1, description="Project name, e.g. 'kalshi-bot'.")


class OpenProject(PCSkill):
    name = "open_project"
    description = "Open one of sir's projects in VS Code or File Explorer, right away."
    Params = ProjectActionParams

    async def run(self, params: ProjectActionParams) -> str:
        result, error = await self.ask(params.action, projects=True, name=params.project)
        return error or result


class StopParams(BaseModel):
    pid: int = Field(description="Process id, from list_projects or whats_running.")


class StopProcess(PCSkill):
    name = "stop_process"
    description = (
        "Stop a program on sir's PC by its process id, right away. Windows itself and "
        "JARVIS are protected. Get the pid from whats_running or list_projects first."
    )
    Params = StopParams

    async def run(self, params: StopParams) -> str:
        result, error = await self.ask("stop", pid=params.pid)
        return error or result


class OpenLinkParams(BaseModel):
    target: str = Field(
        min_length=1,
        description="A web address (https://...), a discord:// or spotify: link, or the name "
        "of a shortcut sir saved (e.g. 'squad chat').",
    )


class OpenLink(PCSkill):
    name = "open_link"
    description = (
        "Open a web page, or a saved shortcut (a Discord channel or DM, a playlist, any link "
        "sir saved), on sir's PC, right away. For 'open YouTube', 'bring up the squad chat'. "
        "For a web search use https://www.google.com/search?q=..."
    )
    Params = OpenLinkParams

    async def run(self, params: OpenLinkParams) -> str:
        shortcuts = await load_shortcuts(self.ctx)
        target = params.target.strip()
        link = shortcuts.get(target.lower())
        if link is None and "://" not in target and not target.startswith("spotify:"):
            if "." in target and " " not in target:
                link = f"https://{target}"  # "youtube.com"
            else:
                names = ", ".join(shortcuts) or "none saved yet"
                return f"No shortcut called {target!r} (saved: {names}). Ask sir for the link."
        result, error = await self.ask("open_url", url=link or target)
        return error or result


class OpenAppParams(BaseModel):
    app: str = Field(min_length=1, description="The app's name, e.g. 'Discord', 'Steam'.")


class OpenApp(PCSkill):
    name = "open_app"
    description = "Open an app on sir's PC by name (anything in the Start menu), right away."
    Params = OpenAppParams

    async def run(self, params: OpenAppParams) -> str:
        result, error = await self.ask("open_app", name=params.app)
        return error or result


class MediaParams(BaseModel):
    action: Literal["play_pause", "next", "previous", "mute", "volume_up", "volume_down"]
    steps: int = Field(1, ge=1, le=25, description="For volume: how many notches (2% each).")


class MediaKeys(PCSkill):
    name = "media_keys"
    description = (
        "Press a media key on sir's PC: play/pause, next, previous, mute, volume up/down. "
        "Works for whatever is playing (YouTube, a game, Spotify without its connection)."
    )
    Params = MediaParams

    async def run(self, params: MediaParams) -> str:
        result, error = await self.ask("media", action=params.action, steps=params.steps)
        return error or result


async def load_shortcuts(ctx: SkillContext) -> dict[str, str]:
    raw = await ctx.db.kv_get(SHORTCUTS_KEY)
    return json.loads(raw) if raw else {}


class SaveShortcutParams(BaseModel):
    name: str = Field(min_length=1, max_length=60, description="What sir calls it.")
    link: str = Field(
        min_length=1,
        description="The link: https://..., a Discord link (https://discord.com/channels/...), "
        "or a Spotify link.",
    )


class SaveShortcut(Skill):
    name = "save_shortcut"
    description = (
        "Remember a link under a name so sir can say 'bring up <name>' later, e.g. a Discord "
        "channel link copied with right-click > Copy Link."
    )
    Params = SaveShortcutParams

    async def run(self, params: SaveShortcutParams) -> str:
        link = params.link.strip()
        # Discord's copied links open in the browser; discord:// opens the app itself.
        link = re.sub(r"^https://(?:ptb\.|canary\.)?discord(?:app)?\.com/", "discord://-/", link)
        if not link.lower().startswith(LINK_PREFIXES):
            return "That isn't a link I can open (web, Discord or Spotify)."
        shortcuts = await load_shortcuts(self.ctx)
        shortcuts[params.name.strip().lower()] = link
        await self.ctx.db.kv_set(SHORTCUTS_KEY, json.dumps(shortcuts))
        return f"Saved: '{params.name}' opens {link}."


class ListShortcuts(Skill):
    name = "list_shortcuts"
    description = "The links sir has saved as shortcuts."
    Params = NoParams

    async def run(self, params: NoParams) -> str:
        shortcuts = await load_shortcuts(self.ctx)
        return _compact(shortcuts) if shortcuts else "No shortcuts saved yet."


class ForgetShortcutParams(BaseModel):
    name: str = Field(min_length=1)


class ForgetShortcut(Skill):
    name = "forget_shortcut"
    description = "Delete one of sir's saved shortcuts."
    Params = ForgetShortcutParams

    async def run(self, params: ForgetShortcutParams) -> str:
        shortcuts = await load_shortcuts(self.ctx)
        if shortcuts.pop(params.name.strip().lower(), None) is None:
            return f"No shortcut called {params.name!r}."
        await self.ctx.db.kv_set(SHORTCUTS_KEY, json.dumps(shortcuts))
        return f"Forgot '{params.name}'."


LINK_PREFIXES = ("http://", "https://", "discord://", "spotify:")


class RunParams(BaseModel):
    project: str = Field(min_length=1, description="Project to run it in.")
    command: str = Field(min_length=1, description="The command, e.g. 'python bot.py'.")


class ProposeCommand(PCSkill):
    name = "propose_command"
    description = (
        "PROPOSE running a command in one of sir's projects (it could change code or data, "
        "so it needs sir's yes). This does NOT run it: ask sir, and call confirm_command "
        "only after they say yes."
    )
    Params = RunParams

    async def run(self, params: RunParams) -> str:
        what = f"run `{params.command}` in {params.project}, in a new console window"
        _pending.clear()
        _pending.update(
            op="run",
            args={"name": params.project, "command": params.command},
            what=what,
            asked_in=current_user_text.get(),
            at=time.monotonic(),
        )
        return f"Not done yet. Ask sir: shall I {what}? Call confirm_command only if they say yes."


class ConfirmCommand(PCSkill):
    name = "confirm_command"
    description = "Run the command proposed with propose_command, after sir has said yes."
    Params = NoParams

    async def run(self, params: NoParams) -> str:
        if not _pending or time.monotonic() - _pending["at"] > PROPOSAL_SECONDS:
            _pending.clear()
            return "Nothing is waiting for a yes. Propose it again with propose_command."
        said = current_user_text.get()
        if said == _pending["asked_in"]:
            return f"Sir hasn't answered yet. Ask: shall I {_pending['what']}?"
        if NO.search(said) or not YES.search(said):
            return f"Sir didn't say yes, so I haven't done it ({_pending['what']})."
        op, args, what = _pending["op"], dict(_pending["args"]), _pending["what"]
        _pending.clear()
        result, error = await self.ask(op, projects=True, **args)
        return error or f"Done ({what}): {result}"
