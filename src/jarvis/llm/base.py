"""Provider-neutral LLM interface.

The rest of JARVIS only talks to `LLMProvider` and the small data types below. Each backend
(Ollama today, maybe Claude or something else later) translates these to and from its own
API format. Swapping models or vendors then means writing one new provider class — nothing
in the bot, brain or skills has to change.
"""

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

Role = Literal["system", "user", "assistant", "tool"]


@dataclass(frozen=True)
class ToolSpec:
    """A tool the model may call: a name, a description, and a JSON Schema for its arguments."""

    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class ToolCall:
    """The model asking us to run a tool with the given arguments."""

    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ChatMessage:
    role: Role
    content: str = ""
    # Set on assistant messages that request tool runs.
    tool_calls: tuple[ToolCall, ...] = ()
    # Set on role="tool" messages: which tool produced this result.
    tool_name: str | None = None
    # Pictures for a vision model (JPEG/PNG bytes), e.g. a screenshot of sir's screen.
    images: tuple[bytes, ...] = ()


@dataclass(frozen=True)
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0


@dataclass(frozen=True)
class LLMResponse:
    message: ChatMessage
    usage: Usage = field(default_factory=Usage)


class LLMUnavailableError(Exception):
    """The model backend could not be reached (e.g. the PC running Ollama is off)."""


class LLMProvider(Protocol):
    """Anything that can hold a conversation and request tool calls."""

    name: str

    async def chat(
        self,
        messages: list[ChatMessage],
        tools: list[ToolSpec],
        *,
        schema: dict[str, Any] | None = None,
    ) -> LLMResponse:
        """Send the conversation; return the model's next message. With `schema` (a JSON
        schema), the reply's content is JSON that fits it (structured output).

        Raises LLMUnavailableError if the backend can't be reached.
        """
        ...

    async def is_available(self) -> bool:
        """Cheap health check: is the backend up and the model present?"""
        ...
