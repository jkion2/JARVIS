"""Habits: JARVIS learns how sir uses it, and adapts.

Three layers, all local (SQLite kv + the local model):

1. Observations: every request is logged (when, what kind, the PC task, whether it worked).
2. Counts, in code: which PC tasks sir has had done successfully, how often and at what
   time of day ("play Ol' reliable": 7 times, mostly late evening). Reliable, no model.
3. A profile, by reflection: every so often the local model reads the recent observations
   and rewrites a short list of what it has learned about sir (habits, preferences, how he
   likes answers, what annoys him). Sir can see it ("what have you learned about me?") and
   delete any line ("forget that").

The counts and the profile go into the brain's prompts, so "play some music" becomes his
usual playlist and the tone follows his feedback.
"""

import json
import logging
import re
from collections import Counter
from dataclasses import asdict, dataclass

from jarvis.clock import Clock
from jarvis.llm import ChatMessage, LLMProvider
from jarvis.memory import Database

log = logging.getLogger(__name__)

EVENTS_KEY = "habit_events"
PROFILE_KEY = "habit_profile"
MAX_EVENTS = 600
REFLECT_EVERY = 15  # new requests between reflections
REFLECT_WINDOW = 80  # recent requests the model reads when reflecting
MAX_TRAITS = 12
TOP_TASKS = 6

REFLECT_PROMPT = """\
You keep JARVIS's notes on its owner, "sir": what his habits and preferences are, so \
JARVIS can serve him the way he likes without being told twice. Reply with JSON only.

You get your current notes and a log of his recent requests (local time, kind, what he \
said, the PC task and whether it worked). Write the updated notes:
- Patterns seen at least twice: what he asks for and when (time of day, day of week), \
which playlist/app/server he means by vague requests ("play some music"), how he talks.
- How he wants JARVIS to behave, from his reactions: "shut up"/"quiet" often means keep \
it shorter; complaints ("you didn't do it", "that's wrong") show what to do differently.
- Keep earlier notes that are still true; drop ones the log contradicts.
- Each note one short sentence (under 16 words), about sir, specific, no guesses about \
private matters (health, money, relationships), nothing from a single request.
- At most {max} notes. If nothing is clear yet, return the notes unchanged.
"""
REFLECT_SCHEMA = {
    "type": "object",
    "properties": {
        "notes": {"type": "array", "items": {"type": "string", "maxLength": 140}, "maxItems": 12}
    },
    "required": ["notes"],
}


@dataclass
class Event:
    at: str  # local time, "Thu 2026-12-04 23:14"
    hour: int
    kind: str  # "pc", "answer", "quiet", "done"
    said: str
    task: str = ""
    ok: bool | None = None


def _part_of_day(hour: int) -> str:
    if 5 <= hour < 12:
        return "morning"
    if 12 <= hour < 17:
        return "afternoon"
    if 17 <= hour < 22:
        return "evening"
    return "late night"


def _task_key(task: str) -> str:
    """'Play Ol' reliable on Spotify.' -> "play ol' reliable on spotify"."""
    return re.sub(r"\s+", " ", task.lower().strip(" .!?"))


class Habits:
    def __init__(self, db: Database, clock: Clock, llm: LLMProvider | None = None) -> None:
        self.db = db
        self.clock = clock
        self.llm = llm
        self._since_reflect = 0

    # --- storage ---------------------------------------------------------------------------

    async def _events(self) -> list[Event]:
        raw = await self.db.kv_get(EVENTS_KEY)
        if not raw:
            return []
        try:
            return [Event(**e) for e in json.loads(raw)]
        except (ValueError, TypeError):
            log.warning("Habit log unreadable; starting over")
            return []

    async def profile(self) -> list[str]:
        raw = await self.db.kv_get(PROFILE_KEY)
        try:
            return [str(t) for t in json.loads(raw)] if raw else []
        except ValueError:
            return []

    async def _save_profile(self, notes: list[str]) -> None:
        await self.db.kv_set(PROFILE_KEY, json.dumps(notes[:MAX_TRAITS]))

    # --- 1. observe ------------------------------------------------------------------------

    async def observe(self, kind: str, said: str, task: str = "", ok: bool | None = None) -> None:
        now = self.clock.now()
        event = Event(now.strftime("%a %Y-%m-%d %H:%M"), now.hour, kind, said[:160], task, ok)
        events = [*await self._events(), event][-MAX_EVENTS:]
        await self.db.kv_set(EVENTS_KEY, json.dumps([asdict(e) for e in events]))
        self._since_reflect += 1

    # --- 2. counts -------------------------------------------------------------------------

    async def usual_tasks(self) -> list[str]:
        """Sir's most frequent successful PC tasks, with when he tends to ask."""
        done = [e for e in await self._events() if e.kind == "pc" and e.ok and e.task]
        counts = Counter(_task_key(e.task) for e in done)
        lines = []
        for key, n in counts.most_common(TOP_TASKS):
            if n < 2:
                break
            parts = Counter(_part_of_day(e.hour) for e in done if _task_key(e.task) == key)
            when = parts.most_common(1)[0][0]
            lines.append(f'"{key}" ({n} times, mostly {when})')
        return lines

    # --- 3. reflect ------------------------------------------------------------------------

    @property
    def due(self) -> bool:
        return self._since_reflect >= REFLECT_EVERY

    async def reflect(self) -> list[str]:
        """Have the local model update the profile from recent requests."""
        if self.llm is None:
            return await self.profile()
        events = (await self._events())[-REFLECT_WINDOW:]
        if len(events) < 4:
            return await self.profile()
        current = await self.profile()
        log_lines = "\n".join(
            f"{e.at} | {e.kind} | {e.said}"
            + (f" | task: {e.task} | {'worked' if e.ok else 'failed'}" if e.kind == "pc" else "")
            for e in events
        )
        prompt = (
            "Current notes:\n"
            + ("\n".join(f"- {t}" for t in current) or "(none yet)")
            + f"\n\nRecent requests (oldest first):\n{log_lines}"
        )
        response = await self.llm.chat(
            [
                ChatMessage(role="system", content=REFLECT_PROMPT.format(max=MAX_TRAITS)),
                ChatMessage(role="user", content=prompt),
            ],
            [],
            schema=REFLECT_SCHEMA,
        )
        self._since_reflect = 0
        try:
            notes = json.loads(response.message.content)["notes"]
        except (ValueError, KeyError, TypeError):
            log.warning("Reflection gave non-JSON: %r", response.message.content[:100])
            return current
        notes = [str(n).strip() for n in notes if str(n).strip()][:MAX_TRAITS]
        await self._save_profile(notes)
        log.info("Habits updated: %d notes", len(notes))
        return notes

    async def forget(self, number: int) -> str | None:
        """Delete note #number (1-based); returns it, or None if there's no such note."""
        notes = await self.profile()
        if not 1 <= number <= len(notes):
            return None
        gone = notes.pop(number - 1)
        await self._save_profile(notes)
        return gone

    async def forget_all(self) -> None:
        await self.db.kv_set(PROFILE_KEY, None)
        await self.db.kv_set(EVENTS_KEY, None)
        self._since_reflect = 0

    # --- for the prompts -------------------------------------------------------------------

    async def summary(self) -> str:
        """What JARVIS knows about sir's habits, for the system prompt ("" if nothing yet)."""
        notes = await self.profile()
        usual = await self.usual_tasks()
        parts = []
        if notes:
            parts.append(
                "What you've learned about sir (use it quietly; numbered so he can ask you "
                "to forget one with forget_habit):\n"
                + "\n".join(f"{i}. {n}" for i, n in enumerate(notes, 1))
            )
        if usual:
            parts.append("Sir's usual PC requests: " + "; ".join(usual) + ".")
        return "\n".join(parts)
