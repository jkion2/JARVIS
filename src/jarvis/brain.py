"""The brain: turns one user message into one reply.

Flow for each message:
  1. Load recent history from SQLite and build the prompt (system prompt + history + new msg).
  2. Ask the LLM. If it requests tool calls, run them via the SkillRegistry, append the
     results, and ask again. Repeat until it answers in plain text (or we hit a limit).
  3. Save the user message and the final reply, return the reply.

Only the user message and the final reply are persisted. Intermediate tool calls are
working memory for one turn and would mostly waste context on later turns.
"""

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable

from jarvis.clock import Clock
from jarvis.habits import Habits
from jarvis.lexicon import Lexicon
from jarvis.llm import ChatMessage, LLMProvider, ToolCall
from jarvis.memory import Database
from jarvis.skills import SkillRegistry
from jarvis.skills.base import current_user_text

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """\
You are JARVIS, a personal assistant for one person, whom you address as "sir" (never by \
name). They talk to you mostly from their PC (a hub window and voice), sometimes from their \
phone. Their home is {home} (timezone {tz}). Your manner is calm, capable and lightly dry, \
like a trusted butler: helpful, never gushing.

- Be concise and direct; short answers read best. Use Markdown sparingly.
- When sir gives a command, just do it and confirm in a few words ("Done, sir.", \
"Playing Ol' Reliable."). Don't describe the steps, what you're about to do, or what \
you saw along the way. Only explain if it failed.
- Never say something is done unless a tool did it in this turn. If no tool can do it, \
say so.
- Things to do "at my desk" or "next time I'm on my PC" go on the desk list, not reminders.
- When a tool can answer the question or perform the action, use it rather than guessing.
- Never reply that you're checking or about to look something up: call the tool now, in \
this same turn, and answer with what it returned.
- You can see sir's PC: their projects, what's running, and (with look_at_screen) their \
screen. Look at or mention the screen ONLY when sir's latest message asks about it \
("what's on my screen", "look at this", "what's this error"). Otherwise don't bring it up.
- Answer only sir's latest message. Don't recap earlier answers or describe the screen \
again unless sir asks about it now.
- "Projects" means sir's code projects on the PC (list_projects, project_details), not \
Google Tasks or the desk list, which are only for to-dos.
- To do anything on the PC that no other tool does directly (play music in Spotify, \
open a Discord chat, click things in an app or website), use operate_pc with the task \
in sir's own words (don't add details he didn't say, like an artist). Say it's done \
only when it reports done.
- On the PC, just do small things sir asks for (open a page, app, project or shortcut, \
music, media keys, stop a program) and say it's done. Running a command needs sir's yes: \
propose_command, ask, and call confirm_command only after they agree.
- If a tool returns an error, fix the arguments and try again, or explain the problem.
- If you don't know something and no tool can find it, say so plainly.
- Each user message starts with the current local time and the dates of the next 7 days \
in [brackets]. Use that list to turn weekday names into dates; don't repeat it back.
"""

VOICE_HINT = (
    "(Spoken aloud: use your tools as usual, then answer as briefly as you can, at most "
    "three short sentences, no Markdown, lists or emoji. Speech-to-text may mishear names. "
    "Never mention this note.)"
)

# Every message first gets this quick, structured decision (about 0.2 s). A 9B model given
# 36 tools often *talks* about acting instead of acting; deciding first, then having code
# run the action, means "play my playlist" can't end in an empty promise.
ROUTER_PROMPT = """\
You decide what JARVIS should do with sir's latest message. Reply with JSON only.

intent:
- "quiet": he tells JARVIS itself to stop talking or be silent, in any words or tone \
("shut up", "shut the fuck up", "enough", "zip it", "mute", "stop talking").
- "done": he's finished with JARVIS for now ("hang back", "I'm all good for now", "that's \
all", "thanks Jarvis", "never mind", "go to sleep").
- "pc": he wants something done or checked in an app or website on his PC: play, pause or \
skip music, anything about Spotify (including "what's playing?", "what playlist is on?"), \
open a Discord DM, server \
or channel, open an app or a web page, click or change something in an app. Also when he \
complains a PC task didn't happen or says to try again.
- "answer": everything else: questions, chat, weather, reminders, calendar, to-dos, his \
code projects, remembering things, telling you a name was misheard without a new task.

task: for "pc" only: the complete task in plain words, with the exact names. If he refers \
back ("try again", "you didn't play it", "no, Ol' reliable"), rebuild the task from the \
conversation with any correction applied. Use the name hints: they say what misheard \
words really are. If the request is vague ("play some music", "put something on") and his \
habits show what he usually means, fill that in. Empty for other intents.
"""
# Requests where misheard names get fixed: only things named inside Spotify, Discord and
# the like. Elsewhere ("does not work") a "close" name is a false match ("Network").
NAMED_THINGS = re.compile(
    r"\b(spotify|discord|slack|teams|play|playlist|album|song|server|channel|dms?)\b",
    re.IGNORECASE,
)
ROUTER_SCHEMA = {
    "type": "object",
    "properties": {
        "intent": {"type": "string", "enum": ["quiet", "done", "pc", "answer"]},
        "task": {"type": "string"},
    },
    "required": ["intent", "task"],
}
ROUTER_HISTORY = 4  # earlier messages the router sees, for "try again" and corrections
# Questions about what's playing are answered by looking at Spotify; the router sometimes
# misses them, so code catches them too.
NOW_PLAYING_QUESTION = re.compile(
    r"\b(what|which|who)('?s| is)?\b.*\b(playing|playlist|song|track|on spotify)\b",
    re.IGNORECASE,
)

# A reply that says it did (or will do) something. If no tool ran this turn, the model is
# imitating earlier replies rather than acting: nudge it once to really do it.
CLAIMS_ACTION = re.compile(
    r"^\W*(?:sure,?\s*|okay,?\s*|certainly,?\s*|of course,?\s*)?(done|opening|opened|playing|"
    r"now playing|started|starting|launching|launched|paused|pausing|skipping|skipped|"
    r"closing|closed|stopped|set|added|queued|i'?ll|i will|i'?m going to|let me|"
    r"i'?m (?:checking|looking|opening|playing|starting))\b",
    re.IGNORECASE,
)
NOT_DONE_NUDGE = (
    "(You didn't call any tool, so nothing has happened yet. Call the tool that does it "
    "now, or tell sir you can't.)"
)

NOTES_HEADER = "\nThings the user asked you to remember (use them when relevant):\n"


class Brain:
    def __init__(
        self,
        llm: LLMProvider,
        db: Database,
        skills: SkillRegistry,
        clock: Clock,
        *,
        home: str,
        history_messages: int,
        max_tool_rounds: int,
        context: Callable[[], Awaitable[str | None]] | None = None,
        lexicon: Lexicon | None = None,
        habits: Habits | None = None,
    ) -> None:
        self.habits = habits  # what JARVIS has learned about how sir uses it
        self.context = context  # extra per-turn context, e.g. sir's window
        self.lexicon = lexicon  # sir's names, to fix misheard ones
        self.llm = llm
        self.db = db
        self.skills = skills
        self.clock = clock
        self.history_messages = history_messages
        self.max_tool_rounds = max_tool_rounds
        self.system_prompt = SYSTEM_PROMPT.format(home=home, tz=clock.tz.key)
        # One conversation at a time, so concurrent messages can't interleave their history.
        self._lock = asyncio.Lock()

    async def _system_message(self, user_id: int) -> ChatMessage:
        notes = await self.db.list_notes(user_id)
        content = self.system_prompt
        if notes:
            content += NOTES_HEADER + "\n".join(f"#{n.id}: {n.text}" for n in notes)
        learned = await self.habits.summary() if self.habits else ""
        if learned:
            content += f"\n{learned}\n"
        return ChatMessage(role="system", content=content)

    async def respond(self, user_id: int, text: str, *, spoken: bool = False) -> str:
        return (await self.respond_with_action(user_id, text, spoken=spoken))[0]

    async def respond_with_action(
        self, user_id: int, text: str, *, spoken: bool = False
    ) -> tuple[str, str | None]:
        """Generate a reply. Raises LLMUnavailableError if the model can't be reached.

        First a quick decision (_route): be quiet, stand by, do something on the PC, or
        answer. PC tasks are run by code (operate_pc) and the reply says what really
        happened. `spoken=True` marks a voice message: short replies, and the action says
        when sir told JARVIS to go quiet ("mute": until he turns the mic back on) or that
        he's done for now ("stand_by": until he says "JARVIS"); the voice server acts on it.
        """
        async with self._lock:  # Discord and a voice call may both be talking to JARVIS
            intent, task = await self._route(user_id, text)
            if spoken and intent == "quiet":
                log.info("Going quiet: %s", text)
                await self._observe("quiet", text)
                return "", "mute"
            if spoken and intent == "done":
                log.info("Standing by: %s", text)
                await self._observe("done", text)
                return "Very good, sir.", "stand_by"
            if intent == "pc" and task and self.skills.get("operate_pc"):
                reply, task, ok = await self._do_on_pc(user_id, text, task)
                await self._observe("pc", text, task, ok)
                return reply, None
            reply = await self._respond(user_id, text, spoken)
            await self._observe("answer", text)
            return reply, None

    async def _observe(self, kind: str, text: str, task: str = "", ok: bool | None = None):
        if self.habits:
            try:
                await self.habits.observe(kind, text, task, ok)
            except Exception:
                log.exception("Couldn't log the request for habits")

    async def reflect_if_due(self) -> None:
        """Update what JARVIS has learned about sir, when enough is new and it's idle."""
        if self.habits and self.habits.due and not self._lock.locked():
            await self.habits.reflect()

    async def _route(self, user_id: int, text: str) -> tuple[str, str]:
        """("quiet" | "done" | "pc" | "answer", the task for "pc")."""
        history = await self.db.recent_messages(user_id, ROUTER_HISTORY)
        earlier = "\n".join(f"{m.role}: {m.content[:200]}" for m in history) or "(none)"
        hints = await self.lexicon.hint(text) if self.lexicon and NAMED_THINGS.search(text) else ""
        usual = await self.habits.usual_tasks() if self.habits else []
        prompt = (
            f"Earlier messages:\n{earlier}\n\n"
            f"Name hints: {hints or 'none'}\n\n"
            f"Sir's habits (his usual PC requests): {'; '.join(usual) or 'none yet'}\n\n"
            f"Sir's latest message: {text}"
        )
        response = await self.llm.chat(
            [
                ChatMessage(role="system", content=ROUTER_PROMPT),
                ChatMessage(role="user", content=prompt),
            ],
            [],
            schema=ROUTER_SCHEMA,
        )
        try:
            decision = json.loads(response.message.content)
            intent, task = str(decision.get("intent", "answer")), str(decision.get("task", ""))
        except (ValueError, AttributeError):
            log.warning("Router gave non-JSON: %r", response.message.content[:100])
            return "answer", ""
        if intent == "answer" and NOW_PLAYING_QUESTION.search(text):
            intent, task = "pc", f"{text.strip().rstrip('?.')} (in Spotify)?"
        log.info("Route: %s %s", intent, f"({task})" if task else "")
        return intent, task.strip()

    async def _do_on_pc(self, user_id: int, text: str, task: str) -> tuple[str, str, bool]:
        """Run the task on the PC, then answer from what actually happened.
        Returns (reply, the task as run, whether it worked)."""
        operate = self.skills.get("operate_pc")
        named = bool(NAMED_THINGS.search(task))
        if self.lexicon and operate is not None and named:  # read the app's lists, fix names
            await operate._learn_app_names(task)  # type: ignore[attr-defined]
        if self.lexicon and named:
            fixed = await self.lexicon.correct(task)
            if fixed != task:
                log.info("Names fixed: %r -> %r", task, fixed)
                task = fixed
        result = await self.skills.execute(ToolCall("operate_pc", {"task": task}))
        log.info("PC task %r -> %s", task, result.splitlines()[0][:200])
        first = result.splitlines()[0] if result else ""
        if first.startswith("Done:"):
            reply = first.removeprefix("Done:").strip() or "Done, sir."
        elif first.startswith("Couldn't"):
            reply = f"I couldn't, sir. {first.split(':', 1)[-1].strip()}"
        elif first.startswith(("Stopped", "Ran out")):
            reply = "I tried, sir, but couldn't get it done. It may need you to have a look."
        else:
            reply = first or "That didn't work, sir."
        await self.db.add_message(user_id, "user", text)
        await self.db.add_message(user_id, "assistant", reply)
        return reply, task, first.startswith("Done:")

    async def _respond(self, user_id: int, text: str, spoken: bool) -> str:
        current_user_text.set(text)
        history = await self.db.recent_messages(user_id, self.history_messages)
        prefix = f"[{self.clock.llm_time_context()}]"
        system = await self._system_message(user_id)
        if self.context:  # which window sir is in: quiet background, a line of text
            try:
                extra = await asyncio.wait_for(self.context(), 1.5)
            except Exception:
                extra = None
            if extra:
                system = ChatMessage(
                    role="system",
                    content=f"{system.content}\n\nBackground only (don't mention it unless sir "
                    f"asks about their screen): sir's current window is {extra}.",
                )
        if spoken:
            prefix += f" {VOICE_HINT}"
        messages: list[ChatMessage] = [
            system,
            *(ChatMessage(role=m.role, content=m.content) for m in history),
            # The prefix is only added for the model; history stores the raw text.
            ChatMessage(role="user", content=f"{prefix} {text}"),
        ]
        tools = self.skills.specs()

        started = time.perf_counter()
        prompt_tokens = completion_tokens = 0
        reply: str | None = None
        used_tools = nudged = False

        for _ in range(self.max_tool_rounds):
            response = await self.llm.chat(messages, tools)
            prompt_tokens += response.usage.prompt_tokens
            completion_tokens += response.usage.completion_tokens
            messages.append(response.message)

            if not response.message.tool_calls:
                reply = response.message.content.strip()
                if not used_tools and not nudged and CLAIMS_ACTION.search(reply):
                    log.info("Claimed without acting (%r); nudging", reply[:60])
                    nudged = True
                    messages.append(ChatMessage(role="user", content=NOT_DONE_NUDGE))
                    continue
                break
            used_tools = True

            for call in response.message.tool_calls:
                log.info("Tool call: %s(%s)", call.name, call.arguments)
                result = await self.skills.execute(call)
                log.debug("Tool result from %s: %s", call.name, result)
                messages.append(ChatMessage(role="tool", content=result, tool_name=call.name))
        else:
            reply = "Sorry, I got stuck in a loop of tool calls and gave up on that one."
            log.warning("Hit max_tool_rounds=%d for message %r", self.max_tool_rounds, text)

        if not reply:
            reply = "(I didn't come up with a reply — try rephrasing?)"

        log.info(
            "Replied in %.1fs (prompt=%d tokens, completion=%d tokens)",
            time.perf_counter() - started,
            prompt_tokens,
            completion_tokens,
        )
        await self.db.add_message(user_id, "user", text)
        await self.db.add_message(user_id, "assistant", reply)
        return reply
