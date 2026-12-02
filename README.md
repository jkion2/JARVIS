# JARVIS

A personal AI assistant I talk to from my phone over Discord. It runs on hardware I own:
a self-hosted LLM on my GPU PC does the thinking, and Python "skills" let it actually do
things (set reminders, check the weather, …) instead of only chatting.

> **Status:** Phase 1 (MVP) complete: chat with conversation memory, single-user allowlist, local LLM.
> See the [roadmap](#roadmap).

## Architecture

```
 Phone / PC                    Home network
┌──────────┐   Discord    ┌─────────────────────────────────────────────┐
│ Discord  │◀───────────▶ │ JARVIS (Python, asyncio)                    │
│   app    │  (outbound   │                                             │
└──────────┘   WebSocket) │  bot.py ──▶ brain.py ──▶ llm/ (LLMProvider) │──LAN──▶ Ollama on GPU PC
                          │    │           │  ▲                         │         (RTX 4070)
                          │    │           ▼  │                         │
                          │    │        skills/ (tools the LLM calls)   │
                          │    ▼                                        │
                          │  memory/ (SQLite: history, reminders, notes)│
                          └─────────────────────────────────────────────┘
```

| Module | Responsibility |
|---|---|
| `bot.py` | Discord I/O. Accepts **only DMs from one allowed user ID**, ignores everyone else silently. Splits long replies; `notify()` sends proactive DMs. |
| `brain.py` | One message in, one reply out: loads history, calls the LLM, runs any requested tools, loops until a plain-text answer, saves the exchange. |
| `llm/` | `LLMProvider` interface + provider-neutral message types. `OllamaProvider` is the only implementation today; adding another backend is one new file. |
| `skills/` | Each skill = name, description, pydantic `Params`, async `run()`. The registry auto-discovers skills, validates the model's arguments, and contains errors. |
| `memory/` | Async SQLite (WAL mode) with a tiny `PRAGMA user_version` migration system. All timestamps stored in UTC. |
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
- **Graceful degradation.** If the GPU PC is off, JARVIS still answers: it says its brain is
  offline. Scheduled features (Phase 3) won't depend on the LLM at all.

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
DM the bot `!help`. Commands: `!status` (is the LLM reachable?), `!reset` (forget history).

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

Then add a test under `tests/` that calls `await RollDice().run(DiceParams(sides=20))`, and
optionally a case to `scripts/compare_models.py` to check that the model actually calls it.

## Roadmap
- [x] **Phase 1:** Discord bot, local LLM chat, conversation memory, user allowlist
- [ ] **Phase 2:** skills: time/date, weather, reminders, "remember that…" notes
- [ ] **Phase 3:** scheduler: reminders pushed on time, morning briefing, service-down alerts
- [ ] **Phase 4:** deploy to an always-on low-power Linux laptop; Tailscale for remote admin
- [ ] **Phase 5:** Wake-on-LAN + PC status, Spotify, calendar, voice ("Hey Jarvis")
