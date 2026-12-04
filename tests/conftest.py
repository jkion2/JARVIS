"""Shared test fixtures and fakes."""

import dataclasses
import json
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from pydantic import BaseModel

from jarvis.clock import Clock
from jarvis.config import Settings
from jarvis.google import GoogleAuth, GoogleClient
from jarvis.llm import ChatMessage, LLMResponse, LLMUnavailableError, ToolSpec
from jarvis.memory import Database
from jarvis.skills import Skill, SkillContext

OWNER = 111
# Frozen "now": Wednesday 2026-12-02 14:30 in Orlando (EST, UTC-5).
NOW_UTC = datetime(2026, 12, 2, 19, 30, tzinfo=UTC)


class FakeLLM:
    """Returns pre-scripted responses in order, and records what it was sent.

    Structured-output calls (the brain's router) are answered separately, from `routes`
    (dicts like {"intent": "pc", "task": "..."}); by default the router says "answer".
    """

    name = "fake"

    def __init__(
        self,
        responses: list[ChatMessage],
        available: bool = True,
        routes: list[dict] | None = None,
    ) -> None:
        self._responses = list(responses)
        self.available = available
        self.routes = list(routes or [])
        self.routed: list[list[ChatMessage]] = []
        self.calls: list[tuple[list[ChatMessage], list[ToolSpec]]] = []

    async def chat(
        self, messages: list[ChatMessage], tools: list[ToolSpec], *, schema: dict | None = None
    ) -> LLMResponse:
        if not self.available:
            raise LLMUnavailableError("fake is offline")
        if schema is not None:
            self.routed.append(list(messages))
            route = self.routes.pop(0) if self.routes else {"intent": "answer", "task": ""}
            return LLMResponse(message=ChatMessage(role="assistant", content=json.dumps(route)))
        self.calls.append((list(messages), list(tools)))
        return LLMResponse(message=self._responses.pop(0))

    async def is_available(self) -> bool:
        return self.available


class FakeClock(Clock):
    """A Clock whose time only moves when the test says so."""

    def __init__(self, start_utc: datetime = NOW_UTC) -> None:
        self.current = start_utc
        super().__init__("America/New_York", now_utc=lambda: self.current)

    def advance(self, **kwargs: float) -> None:
        self.current += timedelta(**kwargs)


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


def make_settings(**overrides: object) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]  # don't read the developer's real .env
        discord_token="test-token",
        allowed_user_id=OWNER,
        **overrides,
    )


@pytest.fixture
async def db() -> AsyncIterator[Database]:
    database = Database(":memory:")
    await database.connect()
    yield database
    await database.close()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture
def http_handler() -> dict[str, Handler]:
    """Tests put a request handler in here: http_handler['fn'] = lambda req: Response(...)."""
    return {"fn": lambda req: httpx.Response(404)}


@pytest.fixture
async def ctx(
    db: Database, clock: FakeClock, http_handler: dict[str, Handler]
) -> AsyncIterator[SkillContext]:
    transport = httpx.MockTransport(lambda req: http_handler["fn"](req))
    async with httpx.AsyncClient(transport=transport) as http:
        yield SkillContext(owner_id=OWNER, db=db, http=http, clock=clock, settings=make_settings())


def write_token(path: Path, expires_in: timedelta) -> None:
    expiry = (datetime.now(UTC) + expires_in).replace(tzinfo=None).isoformat() + "Z"
    path.write_text(
        json.dumps(
            {
                "token": "access-1",
                "refresh_token": "refresh-1",
                "token_uri": "https://oauth2.googleapis.com/token",
                "client_id": "cid",
                "client_secret": "csecret",
                "expiry": expiry,
            }
        ),
        encoding="utf-8",
    )


@pytest.fixture
def google_ctx(ctx: SkillContext, tmp_path: Path) -> SkillContext:
    """A SkillContext logged in to a fake Google account (token valid for an hour)."""
    token = tmp_path / "google_token.json"
    write_token(token, timedelta(hours=1))
    return dataclasses.replace(ctx, google=GoogleClient(ctx.http, GoogleAuth(token)))
