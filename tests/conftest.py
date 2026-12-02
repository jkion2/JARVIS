"""Shared test fixtures and fakes."""

from collections.abc import AsyncIterator

import pytest
from pydantic import BaseModel

from jarvis.llm import ChatMessage, LLMResponse, LLMUnavailableError, ToolSpec
from jarvis.memory import Database
from jarvis.skills import Skill


class FakeLLM:
    """Returns pre-scripted responses in order, and records what it was sent."""

    name = "fake"

    def __init__(self, responses: list[ChatMessage], available: bool = True) -> None:
        self._responses = list(responses)
        self.available = available
        self.calls: list[tuple[list[ChatMessage], list[ToolSpec]]] = []

    async def chat(self, messages: list[ChatMessage], tools: list[ToolSpec]) -> LLMResponse:
        if not self.available:
            raise LLMUnavailableError("fake is offline")
        self.calls.append((list(messages), list(tools)))
        return LLMResponse(message=self._responses.pop(0))

    async def is_available(self) -> bool:
        return self.available


class AddParams(BaseModel):
    a: int
    b: int


class AddSkill(Skill):
    name = "add"
    description = "Add two integers."
    Params = AddParams

    async def run(self, params: AddParams) -> str:
        return str(params.a + params.b)


class BrokenSkill(Skill):
    name = "broken"
    description = "Always fails."

    async def run(self, params: object) -> str:
        raise RuntimeError("boom")


@pytest.fixture
async def db() -> AsyncIterator[Database]:
    database = Database(":memory:")
    await database.connect()
    yield database
    await database.close()
