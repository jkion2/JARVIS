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
import logging
import re
import time
from collections.abc import Awaitable, Callable

from jarvis.clock import Clock
from jarvis.llm import ChatMessage, LLMProvider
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

# Short spoken lines get this quick check first, so "shut the fuck up" or "hang back" works
# however sir phrases it (a phrase list never keeps up), without the full prompt and tools.
VOICE_INTENT_PROMPT = """\
Classify what sir just said to his voice assistant JARVIS (speech-to-text; "mew" means \
"mute"). Reply with one word.

QUIET = he is telling JARVIS itself to stop talking or be silent. Any wording or tone \
counts, even one word: "mute", "enough", "shush", "zip it", "shut up", "shut the fuck up", \
"stop talking", "quiet".
DONE = he is finished with JARVIS for now: "hang back", "I'm all good for now", "that's \
all", "thanks Jarvis", "never mind", "go to sleep".
OTHER = a question or request, including muting or stopping something else ("mute \
Discord", "pause the music", "stop the song", "how do I mute my mic?"), thanks plus a new \
request, or just "okay".
"""
INTENT_MAX_WORDS = 14
INTENT_ACTIONS = {
    "QUIET": ("", "mute"),
    "MUTE": ("", "mute"),  # the model sometimes answers with the word itself
    "DONE": ("Very good, sir.", "stand_by"),
}

# A reply that says it did something. If no tool ran this turn, the model is imitating
# earlier "Done, sir." replies rather than acting: nudge it once to really do it.
CLAIMS_ACTION = re.compile(
    r"^\W*(done|opening|opened|playing|now playing|started|starting|launching|launched|"
    r"paused|pausing|skipping|skipped|closing|closed|stopped|set|added|queued)\b",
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
    ) -> None:
        self.context = context  # extra per-turn context, e.g. sir's window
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
        return ChatMessage(role="system", content=content)

    async def respond(self, user_id: int, text: str, *, spoken: bool = False) -> str:
        return (await self.respond_with_action(user_id, text, spoken=spoken))[0]

    async def respond_with_action(
        self, user_id: int, text: str, *, spoken: bool = False
    ) -> tuple[str, str | None]:
        """Generate a reply. Raises LLMUnavailableError if the model can't be reached.

        `spoken=True` marks a message from a live voice call, so the reply is short and
        free of formatting that can't be read aloud. For spoken lines, the action says when
        sir told JARVIS to go quiet ("mute": until he turns the mic back on) or that he's
        done for now ("stand_by": until he says "JARVIS"); the voice server acts on it.
        """
        async with self._lock:  # Discord and a voice call may both be talking to JARVIS
            if spoken and len(text.split()) <= INTENT_MAX_WORDS:
                intent = await self._voice_intent(text)
                if intent:
                    log.info("Voice intent %s: %s", intent[1], text)
                    return intent
            return await self._respond(user_id, text, spoken), None

    async def _voice_intent(self, text: str) -> tuple[str, str] | None:
        response = await self.llm.chat(
            [
                ChatMessage(role="system", content=VOICE_INTENT_PROMPT),
                ChatMessage(role="user", content=text),
            ],
            [],
        )
        word = response.message.content.strip().upper().strip(".:*` ")
        return INTENT_ACTIONS.get(word.split()[0] if word else "")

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
