"""Compare local models on tool-calling reliability and speed.

Usage:  uv run python scripts/compare_models.py [model ...]

Each case sends one prompt with a set of stand-in tools (the real ones arrive in Phase 2)
and checks whether the model called the expected tool — or correctly called none — with
arguments that pass validation. Each case runs RUNS times because local models are not
deterministic; a model that's right 2 out of 3 times is not reliable enough for reminders.
"""

import asyncio
import sys
import time
from dataclasses import dataclass
from datetime import datetime

from pydantic import BaseModel, ValidationError

from jarvis.llm import ChatMessage, LLMUnavailableError, ToolSpec
from jarvis.llm.ollama_provider import OllamaProvider

DEFAULT_MODELS = ["ornith-1.5:9b", "mimo-v2.6:9b", "bonsai-2:9b"]
RUNS = 3


class TimeArgs(BaseModel):
    pass


class ReminderArgs(BaseModel):
    text: str
    when: datetime  # ISO-8601 timestamp


class NoteArgs(BaseModel):
    text: str


class WeatherArgs(BaseModel):
    location: str | None = None


ARG_MODELS: dict[str, type[BaseModel]] = {
    "get_current_time": TimeArgs,
    "set_reminder": ReminderArgs,
    "save_note": NoteArgs,
    "get_weather": WeatherArgs,
}

TOOLS = [
    ToolSpec(
        "get_current_time",
        "Get the current local date and time.",
        {"type": "object", "properties": {}},
    ),
    ToolSpec(
        "set_reminder",
        "Schedule a reminder that will be sent to the user at a specific time.",
        {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "What to remind the user about."},
                "when": {
                    "type": "string",
                    "description": "ISO-8601 local datetime, e.g. 2026-12-02T18:00:00",
                },
            },
            "required": ["text", "when"],
        },
    ),
    ToolSpec(
        "save_note",
        "Remember a fact the user tells you, for later.",
        {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    ),
    ToolSpec(
        "get_weather",
        "Get the current weather and today's forecast.",
        {
            "type": "object",
            "properties": {"location": {"type": "string", "description": "City; omit for home."}},
        },
    ),
]

SYSTEM = (
    "You are JARVIS, a concise personal assistant. Use a tool whenever one fits. "
    "The current local time is 2026-12-02T14:30:00."
)


@dataclass
class Case:
    prompt: str
    expected_tool: str | None  # None = should answer directly without tools


CASES = [
    Case("what time is it?", "get_current_time"),
    Case("remind me at 6pm to call mom", "set_reminder"),
    Case("in 20 minutes remind me to take the pizza out", "set_reminder"),
    Case("remember that my wifi password is on the fridge", "save_note"),
    Case("do I need an umbrella today?", "get_weather"),
    Case("what's the capital of Japan?", None),
    Case("thanks, that's all", None),
]


def check(case: Case, msg: ChatMessage) -> tuple[bool, str]:
    calls = msg.tool_calls
    if case.expected_tool is None:
        return (
            not calls,
            "answered directly" if not calls else f"called {calls[0].name} needlessly",
        )
    if not calls:
        return False, "no tool call"
    call = calls[0]
    if call.name != case.expected_tool:
        return False, f"wrong tool {call.name}"
    try:
        ARG_MODELS[call.name].model_validate(call.arguments)
    except ValidationError as exc:
        return False, f"bad args {call.arguments} ({exc.error_count()} errors)"
    return True, f"ok {call.arguments}"


async def evaluate(model: str) -> None:
    llm = OllamaProvider(
        host="http://localhost:11434",
        model=model,
        num_ctx=16_384,
        temperature=0.3,
        think=False,
        keep_alive="1m",
        timeout=180,
    )
    if not await llm.is_available():
        print(f"\n## {model}: not available (is it pulled?)")
        return

    # Warm-up so the first case isn't penalised by loading the model into VRAM.
    t0 = time.perf_counter()
    await llm.chat([ChatMessage(role="user", content="hi")], [])
    print(f"\n## {model}  (load + first reply: {time.perf_counter() - t0:.1f}s)")

    passed = total = 0
    latencies: list[float] = []
    for case in CASES:
        results = []
        for _ in range(RUNS):
            messages = [
                ChatMessage(role="system", content=SYSTEM),
                ChatMessage(role="user", content=case.prompt),
            ]
            t0 = time.perf_counter()
            try:
                response = await llm.chat(messages, TOOLS)
            except LLMUnavailableError as exc:
                results.append((False, f"error: {exc}"))
                continue
            latencies.append(time.perf_counter() - t0)
            results.append(check(case, response.message))
        ok = sum(r[0] for r in results)
        passed += ok
        total += RUNS
        print(f"  {ok}/{RUNS}  {case.prompt!r:52} {results[-1][1]}")
    avg = sum(latencies) / len(latencies) if latencies else float("nan")
    print(f"  => {passed}/{total} passed ({passed / total:.0%}), avg {avg:.2f}s per request")


async def main() -> None:
    for model in sys.argv[1:] or DEFAULT_MODELS:
        await evaluate(model)


if __name__ == "__main__":
    asyncio.run(main())
