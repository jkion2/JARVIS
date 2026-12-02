"""Discord interface: receives DMs from the owner, replies, and can DM proactively.

Security model: JARVIS only reacts to direct messages from exactly one Discord user ID.
Messages in servers, from other users, or from bots are dropped without any reply, so a
stranger can't even confirm the bot is listening.

The bot keeps an outbound WebSocket connection to Discord, so no port needs to be opened
on the home network.
"""

import asyncio
import logging
from typing import Protocol

import discord

from jarvis.brain import Brain
from jarvis.llm import LLMUnavailableError

log = logging.getLogger(__name__)

DISCORD_MAX_LEN = 2000

HELP_TEXT = """\
**JARVIS commands**
`!help` — this message
`!status` — check whether my brain (the LLM) is reachable
`!reset` — forget our conversation history
Anything else is a message to me."""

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
    def __init__(self, brain: Brain, allowed_user_id: int) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)
        self.brain = brain
        self.allowed_user_id = allowed_user_id
        # One message at a time, so concurrent messages can't interleave their history.
        self._lock = asyncio.Lock()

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

    async def notify(self, text: str) -> None:
        """Proactively DM the owner (used by the scheduler from Phase 3)."""
        user = self.get_user(self.allowed_user_id) or await self.fetch_user(self.allowed_user_id)
        for chunk in split_message(text):
            await user.send(chunk)
