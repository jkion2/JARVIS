# JARVIS

A personal AI assistant I talk to from my phone over Discord. It runs on hardware I own:
a self-hosted LLM on my GPU PC does the thinking, and Python "skills" let it actually do
things (set reminders, check the weather, …) instead of only chatting.

> **Status:** Phase 2 skills built; Google integration awaiting a live test. Next up: the
> morning briefing. See the [roadmap](#roadmap).

## What it can do

| Ask | Skill |
|---|---|
| "Do I need an umbrella today?" / "Weather in Tampa this weekend?" | `get_weather` (Open-Meteo, no API key) |
| "Remind me at 6pm to call mom" / "…in 20 minutes…" / "…Friday at 7:15pm…" | `set_reminder`, delivered as a DM on time |
| "What reminders do I have?" / "Cancel reminder 3" | `list_reminders`, `cancel_reminder` |
| "Remember that my locker code is 4417" / "Forget that" | `remember`, `forget` (notes are always in context) |
| "What's on today?" / "Am I free Friday?" | `list_calendar_events` (Google Calendar) |
| "Add dentist Thursday 3pm to my calendar" | `add_calendar_event` |
| "Add buy milk to my to-do list" / "What's on my list?" / "Mark pay rent done" | `add_task`, `list_tasks`, `complete_task` (Google Tasks) |

Commands that work even when the LLM is offline: `!help`, `!status`, `!reminders`, `!notes`, `!reset`.

## Architecture

```
 Phone / PC                    Home network
┌──────────┐   Discord    ┌─────────────────────────────────────────────┐
│ Discord  │◀───────────▶ │ JARVIS (Python, asyncio)                    │
│   app    │  (outbound   │                                             │
└──────────┘   WebSocket) │  bot.py ──▶ brain.py ──▶ llm/ (LLMProvider) │──LAN──▶ Ollama on GPU PC
                          │    │           │  ▲                         │         (RTX 4070)
                          │    │           ▼  │                         │
                          │    │        skills/ (tools the LLM calls)   │──HTTPS──▶ Open-Meteo
                          │    ▼           │                            │
                          │  memory/ (SQLite: history, reminders, notes)│
                          │    ▲                                        │
                          │  scheduler.py (due reminders ──▶ bot DMs)   │
                          └─────────────────────────────────────────────┘
```

| Module | Responsibility |
|---|---|
| `bot.py` | Discord I/O. Accepts **only DMs from one allowed user ID**, ignores everyone else silently. Splits long replies; `notify()` sends proactive DMs. |
| `brain.py` | One message in, one reply out: loads history, calls the LLM, runs any requested tools, loops until a plain-text answer, saves the exchange. |
| `llm/` | `LLMProvider` interface + provider-neutral message types. `OllamaProvider` is the only implementation today; adding another backend is one new file. |
| `skills/` | Each skill = name, description, pydantic `Params`, async `run()`. The registry auto-discovers skills, validates the model's arguments, and contains errors. Skills get shared resources (DB, HTTP client, clock, settings) through a `SkillContext`. |
| `scheduler.py` | Polls SQLite for due reminders and DMs them. Never calls the LLM, so reminders arrive even when the GPU PC is off; anything missed while JARVIS was down is sent on restart, marked late. |
| `memory/` | Async SQLite (WAL mode) with a tiny `PRAGMA user_version` migration system. All timestamps stored in UTC. |
| `clock.py` | Timezone handling in one place: store in UTC, convert for input/display. Injectable, so tests freeze time. |
| `config.py` | Typed settings from `.env` via pydantic-settings. Fails fast on missing secrets. |

### Design decisions

- **Discord as the interface.** Free push notifications on every device, and the bot connects
  *outbound* to Discord, so **no ports are opened** on the home network.
- **Self-hosted LLM.** Inference runs on my own GPU via Ollama: no per-message API cost and
  conversations stay at home. The LLM sits behind an interface, so a hosted model could be
  added as a fallback later without touching the rest of the code.
- **Model chosen by measurement.** `scripts/compare_models.py` scores candidate models on
  whether they call the right tool with valid arguments (each prompt is run several times,
  since local models aren't deterministic).
- **Defensive tool execution.** Small models sometimes send bad arguments. Every tool call is
  validated with pydantic; errors are returned to the model so it can retry, and a failing
  skill can't crash the bot. A round limit stops runaway tool loops.
- **Tool parameters shaped for small models.** Benchmarking showed a 9B model turning
  "6pm" (said at 2:30pm) into 18:30, because it copied the minutes from the current time.
  Instead of one ISO timestamp, `set_reminder` now takes simple pieces (`time: "18:00"`,
  optional `date`, or `in_minutes`) and Python does the date arithmetic. Accuracy on the
  reminder cases went from 0/3 to 3/3 on every model tested.
- **Dates spelled out for the model.** The same model mapped "Friday" to Saturday's date on
  every run. Each message now starts with the current time and the dates of the next seven
  days, which took the full 21-case benchmark from 90% to 100%.
- **Google without the heavy SDK.** Calendar and Tasks are called through a ~50-line async
  REST wrapper. OAuth access tokens are refreshed with the same async HTTP client, because
  google-auth's built-in refresh is synchronous and would block the event loop. Scopes are
  the minimum needed (calendar events and tasks only).
- **Graceful degradation.** If the GPU PC is off, JARVIS still answers: it says its brain is
  offline. Reminders and the `!` commands don't need the LLM at all.

## Setup

### Prerequisites
- Python 3.12+ and [uv](https://docs.astral.sh/uv/)
- [Ollama](https://ollama.com) with a tool-capable model: `ollama pull bonsai-2:9b`
- A Discord account

### 1. Create the Discord bot
1. [Discord Developer Portal](https://discord.com/developers/applications) → **New Application**.
2. **Bot** tab: **Reset Token** and copy it; turn **off** *Public Bot*; turn **on** *Message Content Intent*.
3. **OAuth2 → URL Generator**: scope `bot`, permissions *Send Messages* + *Read Message History*.
   Open the URL and add the bot to a private server of your own (Discord only lets bots DM
   users they share a server with).
4. Discord **Settings → Advanced → Developer Mode** on, then right-click yourself → **Copy User ID**.

### 2. Configure and run
```bash
git clone <this repo> && cd JARVIS
uv sync                       # creates .venv and installs locked dependencies
cp .env.example .env          # then fill in DISCORD_TOKEN and ALLOWED_USER_ID
uv run python -m jarvis
```
### 3. Optional: connect Google Calendar and Tasks
1. In [Google Cloud Console](https://console.cloud.google.com), create a project and enable
   the **Google Calendar API** and **Google Tasks API**.
2. **Google Auth Platform**: set up Branding (External), add yourself under Audience, and
   **publish** the app. Refresh tokens for apps left in "Testing" expire after 7 days.
3. **Clients → Create client → Desktop app**. Download the JSON to `secrets/google_client.json`.
4. `uv run python -m jarvis.google.login`, approve access in the browser (click through the
   "unverified app" screen; it's your own app), then restart JARVIS.

DM the bot `!help` to see the commands. Home location and timezone default to Orlando, FL
(`America/New_York`); change them in `.env`.

### Development
```bash
uv run python -m pytest       # tests (no Discord or Ollama needed; the LLM is faked)
uv run ruff check . && uv run ruff format .
uv run python scripts/compare_models.py [model ...]   # benchmark models' tool calling
```

## Adding a skill

Create a file in `src/jarvis/skills/builtin/`. It's discovered automatically:

```python
from pydantic import BaseModel, Field

from jarvis.skills import Skill


class DiceParams(BaseModel):
    sides: int = Field(default=6, ge=2, description="Number of sides on the die.")


class RollDice(Skill):
    name = "roll_dice"
    description = "Roll a die and return the result."  # the model reads this, so be clear
    Params = DiceParams

    async def run(self, params: DiceParams) -> str:
        import random

        return str(random.randint(1, params.sides))
```

Inside `run()`, `self.ctx` gives you the database, a shared HTTP client, the clock and the
settings. Then:
1. Add a test under `tests/` that calls `await RollDice(ctx).run(DiceParams(sides=20))`
   (the `ctx` fixture in `tests/conftest.py` provides an in-memory DB, a frozen clock and a
   fake HTTP layer).
2. Add a case to `scripts/compare_models.py` and run it, to check that the model actually
   calls the new skill correctly. Tool descriptions matter more than you'd expect with
   small models.

## Roadmap
- [x] **Phase 1:** Discord bot, local LLM chat, conversation memory, user allowlist
- [ ] **Phase 2:** skills
  - [x] time awareness, weather, reminders (pushed on time), "remember that…" notes
  - [x] Google Calendar and Google Tasks
- [ ] **Phase 3:** morning briefing, service-down alerts
- [ ] **Phase 4:** deploy to an always-on low-power Linux laptop; Tailscale for remote admin
- [ ] **Phase 5:** Wake-on-LAN + PC status, Spotify, calendar, voice ("Hey Jarvis")
