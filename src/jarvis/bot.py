"""Discord interface: receives DMs from the owner, replies, and can DM proactively.

Security model: JARVIS only reacts to direct messages from exactly one Discord user ID.
Messages in servers, from other users, or from bots are dropped without any reply, so a
stranger can't even confirm the bot is listening.

The bot keeps an outbound WebSocket connection to Discord, so no port needs to be opened
on the home network.
"""

import asyncio
import logging
from collections.abc import Callable, Coroutine
from typing import Any, Protocol

import discord

from jarvis.alerts import AlertManager
from jarvis.brain import Brain
from jarvis.briefing import BriefingScheduler
from jarvis.clock import fmt_local
from jarvis.llm import LLMUnavailableError
from jarvis.monitoring import Monitor

log = logging.getLogger(__name__)

DISCORD_MAX_LEN = 2000

HELP_TEXT = """\
**JARVIS commands**
`!help` — this message
`!status` — check whether my brain (the LLM) is reachable
`!reset` — forget our conversation history
`!reminders` — upcoming reminders
`!notes` — things you've asked me to remember
`!health` — system and service status
`!briefing` — send the morning briefing now
`!unmute` — turn alerts back on
`!voice` — link to talk to me out loud
These all work even when my brain is offline. Anything else is a message to me.
(To mute alerts, just ask: "mute alerts until 7am".)"""

OFFLINE_TEXT = (
    "My brain is offline right now — the PC running the model is off or unreachable. "
    "Try again once it's up."
)


class _AuthorLike(Protocol):
    id: int
    bot: bool


def is_authorized(author: _AuthorLike, is_dm: bool, allowed_user_id: int) -> bool:
    """True only for a direct message from the allowed, human user."""
    return is_dm and not author.bot and author.id == allowed_user_id


def split_message(text: str, limit: int = DISCORD_MAX_LEN) -> list[str]:
    """Split text into chunks <= limit, preferring line breaks, then spaces, as cut points."""
    chunks: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = text.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n ")
    if text:
        chunks.append(text)
    return chunks


class JarvisBot(discord.Client):
    def __init__(
        self,
        brain: Brain,
        allowed_user_id: int,
        background_jobs: list[Callable[[], Coroutine[Any, Any, None]]] | None = None,
        briefing: BriefingScheduler | None = None,
        alerts: AlertManager | None = None,
        monitor: Monitor | None = None,
        voice_link: str | None = None,
    ) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)
        self.brain = brain
        self.allowed_user_id = allowed_user_id
        self.briefing = briefing
        self.alerts = alerts
        self.monitor = monitor
        self.voice_link = voice_link
        # One message at a time, so concurrent messages can't interleave their history.
        self._lock = asyncio.Lock()
        self._background_jobs = background_jobs or []
        self._tasks: list[asyncio.Task[None]] = []

    async def setup_hook(self) -> None:
        """Called once by discord.py before connecting: start background jobs."""
        for job in self._background_jobs:
            self._tasks.append(asyncio.create_task(self._run_when_ready(job)))

    async def _run_when_ready(self, job: Callable[[], Coroutine[Any, Any, None]]) -> None:
        await self.wait_until_ready()  # can't send DMs before we're connected
        await job()

    async def on_ready(self) -> None:
        log.info("Connected to Discord as %s (id=%s)", self.user, self.user and self.user.id)

    async def on_message(self, message: discord.Message) -> None:
        if message.author == self.user:
            return
        is_dm = isinstance(message.channel, discord.DMChannel)
        if not is_authorized(message.author, is_dm, self.allowed_user_id):
            if is_dm and not message.author.bot:
                log.warning("Ignored DM from unauthorized user id=%s", message.author.id)
            return

        text = message.content.strip()
        if not text:
            return

        command = text.lower()
        if command == "!help":
            await message.channel.send(HELP_TEXT)
        elif command == "!reset":
            n = await self.brain.db.clear_history(message.author.id)
            await message.channel.send(f"Done, I forgot {n} messages.")
        elif command == "!status":
            up = await self.brain.llm.is_available()
            await message.channel.send(
                f"Brain: {'online ✅' if up else 'offline ❌'} ({self.brain.llm.name})\n"
                f"Skills: {', '.join(self.brain.skills.names) or 'none yet'}"
            )
        elif command == "!reminders":
            reminders = await self.brain.db.pending_reminders(message.author.id)
            lines = [
                f"#{r.id} {fmt_local(r.due_at, self.brain.clock)}: {r.text}" for r in reminders
            ]
            await message.channel.send("\n".join(lines) or "No upcoming reminders.")
        elif command == "!notes":
            notes = await self.brain.db.list_notes(message.author.id)
            lines = [f"#{n.id}: {n.text}" for n in notes]
            for chunk in split_message("\n".join(lines) or "No saved notes."):
                await message.channel.send(chunk)
        elif command == "!health":
            text = self.monitor.summary() if self.monitor else "Monitoring is off."
            if self.alerts and (until := await self.alerts.muted_until()):
                text += f"\n🔕 Alerts muted until {fmt_local(until, self.brain.clock)}"
            await message.channel.send(text)
        elif command == "!briefing":
            if self.briefing is None:
                await message.channel.send("The morning briefing is turned off (BRIEFING_TIME).")
            else:
                async with message.channel.typing():
                    await self.briefing.send_now()
        elif command == "!voice":
            await message.channel.send(
                f"🎙️ Tap to talk (keep this link private, it contains your access code):\n"
                f"{self.voice_link}\nTip: open it in Safari and use Share → Add to Home Screen."
                if self.voice_link
                else "Voice isn't set up (VOICE_ENABLED and VOICE_PUBLIC_URL in .env)."
            )
        elif command == "!unmute":
            if self.alerts:
                await self.alerts.unmute()
            await message.channel.send("🔔 Alerts are on.")
        else:
            await self._reply(message, text)

    async def _reply(self, message: discord.Message, text: str) -> None:
        async with self._lock, message.channel.typing():
            try:
                reply = await self.brain.respond(message.author.id, text)
            except LLMUnavailableError as exc:
                log.warning("LLM unavailable: %s", exc)
                reply = OFFLINE_TEXT
            except Exception:
                log.exception("Unexpected error while handling a message")
                reply = "Something went wrong on my end — check the logs."
        for chunk in split_message(reply):
            await message.channel.send(chunk)

    async def notify(self, user_id: int, text: str) -> None:
        """Proactively DM a user (only ever the owner, enforced here)."""
        if user_id != self.allowed_user_id:
            raise PermissionError(f"Refusing to message non-owner user {user_id}")
        user = self.get_user(user_id) or await self.fetch_user(user_id)
        for chunk in split_message(text):
            await user.send(chunk)
