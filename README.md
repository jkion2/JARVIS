# JARVIS

A personal AI assistant I talk to from my phone over Discord. It runs on hardware I own:
a self-hosted LLM on my GPU PC does the thinking, and Python "skills" let it actually do
things (set reminders, check the weather, …) instead of only chatting.

> **Status:** Phase 3 complete (pending on-phone voice testing). Next: deploying to the always-on laptop. See the [roadmap](#roadmap).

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
| "Is everything OK?" / "Is the internet down?" | `system_status` |
| "Mute alerts until 7am" / "…for 2 hours" / "Turn alerts back on" | `mute_alerts`, `unmute_alerts` |

**Proactive messages (no LLM needed, so they work when the GPU PC is off):**
- **Morning briefing** at 7:00: weather, today's calendar, open tasks, today's reminders
  and any system problems. Each section fails independently. If JARVIS was down at 7:00,
  it catches up when it starts (until noon).
- **Alerts** when something breaks and again when it recovers: internet, router, Ollama on
  the gaming PC, running on battery (= a power cut, on the laptop server), low disk, high
  memory, CPU temperature, plus any URLs or `host:port`s listed in `MONITOR_SERVICES`.
  Muted alerts are saved and sent as one digest when the mute ends.

**Live voice calls:** a hands-free web app on my iPhone's home screen. I talk, JARVIS
answers out loud in a British voice, and I can interrupt it mid-sentence. Same brain,
skills and conversation history as Discord. Speech is recognized by Whisper on the GPU and
spoken by Kokoro, both running locally; it's reached privately over Tailscale.

Commands that work even when the LLM is offline: `!help`, `!status`, `!health`, `!briefing`,
`!reminders`, `!notes`, `!unmute`, `!voice`, `!reset`.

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
| `scheduler.py` | `periodic()` background loops, and the reminder poller. Nothing here calls the LLM, so it all works when the GPU PC is off; reminders missed while JARVIS was down are sent on restart, marked late. |
| `monitoring/` | Health checks (each returns ok / problem / unknown) and a `Monitor` that alerts only after N consecutive failures, and only on state changes (down, then recovered with its duration). The gaming PC being switched off counts as "unknown", never as an outage. |
| `alerts.py` | Single path for alerts: logged to SQLite, sent immediately, or held while muted and delivered as a digest. The mute persists across restarts. |
| `briefing.py` | Template-built morning briefing; runs once a day, tracked in SQLite. |
| `voice/` | Live voice calls. An aiohttp server streams 16 kHz mic audio in over a WebSocket; an adaptive-noise-floor endpointer finds where each utterance ends; Whisper (large-v3-turbo, CUDA) transcribes; the brain answers in "spoken" mode; Kokoro synthesizes it one sentence at a time so playback starts before the whole reply is rendered. Barge-in: talking over JARVIS stops it, with a higher threshold while it speaks so its own echo doesn't. |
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
- **Voice as my own web app, not Discord voice.** Discord bots can't join DM calls, and
  receiving audio needs unofficial libraries that break with Discord's voice encryption.
  A small web app over Tailscale gives full control of the audio pipeline, HTTPS (which
  iPhones require for the microphone) and no open ports. It also has an access code,
  compared in constant time.
- **Measured, not guessed, latency.** `scripts/voice_roundtrip.py` synthesizes a question,
  streams it in real time through the real server and models, and reports time from
  "stopped talking" to "first sound". The reply is spoken sentence by sentence, with the
  first chunk cut at a comma so audio starts sooner.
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

### 4. Optional: voice calls (needs an NVIDIA GPU)
1. `uv sync --extra voice` (Whisper, Kokoro and CUDA libraries; models download on first start).
2. In `.env`: `VOICE_ENABLED=true` and `VOICE_TOKEN=` a random access code.
3. Install [Tailscale](https://tailscale.com) on the PC and the phone, turn on **HTTPS
   certificates** in the admin console (DNS page), then run `tailscale serve --bg 8765`.
   Put the `https://<pc>.<tailnet>.ts.net` address it prints in `VOICE_PUBLIC_URL`.
4. Restart JARVIS, DM it `!voice`, open the link in Safari, then **Share → Add to Home Screen**.

DM the bot `!help` to see the commands. Home location and timezone default to Orlando, FL
(`America/New_York`); change them in `.env`.

### Development
```bash
uv sync --extra voice         # note: a plain `uv sync` removes the voice packages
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
- [x] **Phase 2:** skills
  - [x] time awareness, weather, reminders (pushed on time), "remember that…" notes
  - [x] Google Calendar and Google Tasks
- [x] **Phase 3:** proactive JARVIS + voice
  - [x] morning briefing, system/service monitoring, alerts with chat-controlled muting
  - [x] live voice calls from the phone (Whisper + Kokoro, barge-in, over Tailscale)
- [ ] **Phase 4:** deploy to an always-on low-power Linux laptop; Tailscale for remote admin
- [ ] **Phase 5:** Wake-on-LAN + PC status, Spotify, "Hey Jarvis" wake word, phone-number calls
