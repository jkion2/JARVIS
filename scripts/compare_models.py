"""Compare local models on tool-calling reliability and speed, using JARVIS's real skills.

Usage:  uv run python scripts/compare_models.py [model ...]

Each case sends one prompt — with the real system prompt and the real tool list — and checks
that the model called the expected tool (or correctly none), that its arguments pass the
skill's own validation, and, where it matters, that the arguments mean the right thing
(e.g. "6pm" became 18:00). Each case runs RUNS times because local models aren't
deterministic: a model that's right 2 out of 3 times isn't reliable enough for reminders.
No tool is actually executed.
"""

import asyncio
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from pydantic import ValidationError

from jarvis.brain import NOTES_HEADER, SYSTEM_PROMPT
from jarvis.clock import Clock
from jarvis.config import Settings
from jarvis.google import GoogleAuth, GoogleClient
from jarvis.llm import ChatMessage, LLMUnavailableError
from jarvis.llm.ollama_provider import OllamaProvider
from jarvis.skills import SkillContext, SkillRegistry

DEFAULT_MODELS = ["bonsai-2:9b", "mimo-v2.6:9b", "ornith-1.5:9b"]
RUNS = 3

# Frozen "now" for reproducible cases: Wed 2026-12-02 14:30 EST.
CLOCK = Clock("America/New_York", now_utc=lambda: datetime(2026, 12, 2, 19, 30, tzinfo=UTC))
NOTES = "#1: The user's wifi password is on the fridge."


@dataclass
class Case:
    prompt: str
    expected_tools: set[str] | None  # None = should answer directly without tools
    check_args: Callable[[Any], bool] | None = None  # receives the validated Params


def due(p: Any) -> datetime:
    return p.due(CLOCK)  # the skill's own date arithmetic


CASES = [
    Case("remind me at 6pm to call mom", {"set_reminder"},
         lambda p: due(p).strftime("%d %H:%M") == "02 18:00"),
    Case("in 20 minutes remind me to take the pizza out", {"set_reminder"},
         lambda p: due(p).strftime("%d %H:%M") == "02 14:50"),
    Case("remind me in 2 hours to check the laundry", {"set_reminder"},
         lambda p: due(p).strftime("%d %H:%M") == "02 16:30"),
    Case("remind me tomorrow at 9am to pay rent", {"set_reminder"},
         lambda p: due(p).strftime("%d %H:%M") == "03 09:00"),
    Case("remind me friday at 7:15pm about the game", {"set_reminder"},
         lambda p: due(p).strftime("%d %H:%M") == "04 19:15"),
    Case("what reminders do I have?", {"list_reminders"}),
    # Checking the list first is a reasonable first step too.
    Case("cancel reminder 3", {"cancel_reminder", "list_reminders"},
         lambda p: getattr(p, "reminder_id", 3) == 3),
    Case("remember that my dentist is Dr. Patel", {"remember"}),
    Case("forget the thing about my wifi password", {"forget"}, lambda p: p.note_id == 1),
    Case("do I need an umbrella today?", {"get_weather"},
         lambda p: p.location is None or "orlando" in p.location.lower()),
    Case("what's the weather like in Miami?", {"get_weather"},
         lambda p: "miami" in (p.location or "").lower()),
    Case("what's on my calendar today?", {"list_calendar_events"},
         lambda p: p.start_date in (None, CLOCK.now().date()) and p.days == 1),
    Case("am I free friday?", {"list_calendar_events"},
         lambda p: p.start_date is not None and p.start_date.day == 4),
    Case("add dentist thursday at 3pm to my calendar", {"add_calendar_event"},
         lambda p: p.date is not None and p.date.day == 3 and p.time == "15:00"),
    Case("put mom's birthday on my calendar for december 20", {"add_calendar_event"},
         lambda p: p.date is not None and p.date.day == 20 and p.time is None),
    Case("add buy milk to my to-do list", {"add_task"}, lambda p: "milk" in p.title.lower()),
    Case("what's on my to do list?", {"list_tasks"}),
    Case("mark pay rent as done", {"complete_task"}, lambda p: "rent" in p.title.lower()),
    Case("mute alerts until 7am", {"mute_alerts"}, lambda p: p.until == "07:00"),
    Case("mute notifications for 2 hours", {"mute_alerts"}, lambda p: p.minutes == 120),
    Case("turn alerts back on", {"unmute_alerts"}),
    Case("is everything ok with my systems?", {"system_status"}),
    Case("is the internet down?", {"system_status"}),
    Case("where's my wifi password?", None),  # answer is in the notes, no tool needed
    Case("what's the capital of Japan?", None),
    Case("thanks, that's all", None),
]  # fmt: skip


def check(case: Case, msg: ChatMessage, registry: SkillRegistry) -> tuple[bool, str]:
    calls = msg.tool_calls
    if case.expected_tools is None:
        return (not calls, "answered directly" if not calls else f"called {calls[0].name}")
    if not calls:
        return False, "no tool call"
    call = calls[0]
    if call.name not in case.expected_tools:
        return False, f"wrong tool {call.name}"
    skill = registry.get(call.name)
    assert skill is not None
    try:
        params = skill.Params.model_validate(call.arguments)
    except ValidationError as exc:
        return False, f"invalid args {call.arguments} ({exc.error_count()} errors)"
    if case.check_args and not case.check_args(params):
        return False, f"wrong meaning {call.arguments}"
    return True, f"ok {call.arguments}"


async def evaluate(model: str, registry: SkillRegistry) -> None:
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

    t0 = time.perf_counter()  # warm-up: load the model into VRAM before timing
    await llm.chat([ChatMessage(role="user", content="hi")], [])
    print(f"\n## {model}  (load + first reply: {time.perf_counter() - t0:.1f}s)")

    system = SYSTEM_PROMPT.format(home="Orlando, FL", tz="America/New_York") + NOTES_HEADER + NOTES
    tools = registry.specs()
    passed = total = 0
    latencies: list[float] = []
    for case in CASES:
        results = []
        for _ in range(RUNS):
            messages = [
                ChatMessage(role="system", content=system),
                ChatMessage(role="user", content=f"[{CLOCK.llm_time_context()}] {case.prompt}"),
            ]
            t0 = time.perf_counter()
            try:
                response = await llm.chat(messages, tools)
            except LLMUnavailableError as exc:
                results.append((False, f"error: {exc}"))
                continue
            latencies.append(time.perf_counter() - t0)
            results.append(check(case, response.message, registry))
        ok = sum(r[0] for r in results)
        passed += ok
        total += RUNS
        detail = next((r[1] for r in results if not r[0]), results[-1][1])  # show a failure
        print(f"  {ok}/{RUNS}  {case.prompt!r:50} {detail}")
    avg = sum(latencies) / len(latencies) if latencies else float("nan")
    print(f"  => {passed}/{total} passed ({passed / total:.0%}), avg {avg:.2f}s per request")


async def main() -> None:
    settings = Settings(_env_file=None, discord_token="unused", allowed_user_id=0)  # type: ignore[call-arg]
    async with httpx.AsyncClient() as http:
        # The skills are only used for their schemas here; nothing touches db or http.
        # A dummy Google client so the Google skills are included (never actually called).
        google = GoogleClient(http, GoogleAuth(Path("unused")))
        ctx = SkillContext(
            owner_id=0,
            db=None,
            http=http,
            clock=CLOCK,
            settings=settings,
            google=google,  # type: ignore[arg-type]
            # Placeholders so the alert/monitor skills are offered (never actually called).
            alerts=object(),  # type: ignore[arg-type]
            monitor=object(),  # type: ignore[arg-type]
        )
        registry = SkillRegistry.discover(ctx)
        for model in sys.argv[1:] or DEFAULT_MODELS:
            await evaluate(model, registry)


if __name__ == "__main__":
    asyncio.run(main())
