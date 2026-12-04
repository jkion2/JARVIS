"""The contract every skill follows.

A skill is a small class with:
  * `name` / `description` — what the model sees when deciding whether to call it,
  * `Params` — a pydantic model describing its arguments (turned into JSON Schema for the
    model, and used to validate whatever arguments the model actually sends), and
  * `run()` — the async function that does the work and returns text for the model.

Every skill receives a `SkillContext` with shared resources (database, HTTP client, clock,
settings), so skills never create their own connections and tests can pass fakes.

Small local models sometimes send wrong or missing arguments, so validating with
pydantic before running anything is important: on failure we send the validation error
back to the model so it can correct itself instead of the skill crashing.
"""

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar

import httpx
from pydantic import BaseModel, ConfigDict

from jarvis.clock import Clock
from jarvis.llm import LLMProvider, ToolSpec

if TYPE_CHECKING:
    from jarvis.alerts import AlertManager
    from jarvis.config import Settings
    from jarvis.google import GoogleClient
    from jarvis.habits import Habits
    from jarvis.lexicon import Lexicon
    from jarvis.memory import Database
    from jarvis.monitoring import Monitor
    from jarvis.pc import PCBridge
    from jarvis.spotify import Spotify


@dataclass(frozen=True)
class SkillContext:
    owner_id: int  # the Discord user JARVIS serves; owns reminders/notes
    db: "Database"
    http: httpx.AsyncClient
    clock: Clock
    settings: "Settings"
    google: "GoogleClient | None" = None  # None until the owner has logged in to Google
    alerts: "AlertManager | None" = None
    monitor: "Monitor | None" = None
    pc: "PCBridge | None" = None  # sir's PC (projects, screen, actions)
    spotify: "Spotify | None" = None  # None until SPOTIFY_CLIENT_ID and HUB_PUBLIC_URL are set
    # Ask the vision model about a picture: (question, image bytes) -> answer.
    vision: Callable[[str, bytes], Awaitable[str]] | None = None
    llm: LLMProvider | None = None  # for skills that think in steps (operate_pc)
    lexicon: "Lexicon | None" = None  # sir's names (playlists, servers, friends)
    habits: "Habits | None" = None  # what JARVIS has learned about sir's habits


# What sir said in the turn being answered: lets a skill check for a real "yes" from sir
# rather than trusting the model's word for it (see skills/builtin/pc.py).
current_user_text: ContextVar[str] = ContextVar("current_user_text", default="")


class NoParams(BaseModel):
    """Use for skills that take no arguments."""

    model_config = ConfigDict(extra="forbid")


class Skill(ABC):
    name: ClassVar[str]
    description: ClassVar[str]
    Params: ClassVar[type[BaseModel]] = NoParams

    def __init__(self, ctx: SkillContext) -> None:
        self.ctx = ctx

    @classmethod
    def is_enabled(cls, ctx: SkillContext) -> bool:
        """Override to hide a skill when it isn't configured (e.g. no Google login yet)."""
        return True

    @abstractmethod
    async def run(self, params: Any) -> str:
        """Do the work. `params` is an instance of `self.Params`. Return text for the model."""

    def spec(self) -> ToolSpec:
        schema = self.Params.model_json_schema()
        schema.pop("title", None)  # noise for the model
        return ToolSpec(name=self.name, description=self.description, parameters=schema)
