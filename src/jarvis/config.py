"""Application settings, loaded from environment variables / the `.env` file.

pydantic-settings reads each field from an env var of the same name (case-insensitive),
validates its type, and fails fast at startup if a required secret is missing — much
better than discovering a typo'd variable name when the bot first tries to use it.
"""

from pathlib import Path

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Discord ---
    # SecretStr hides the value in logs/reprs: printing settings shows '**********'.
    discord_token: SecretStr
    # The only Discord user JARVIS will talk to. Everyone else is silently ignored.
    allowed_user_id: int

    # --- LLM (Ollama) ---
    ollama_host: str = "http://localhost:11434"
    # Chosen with scripts/compare_models.py: best tool-call accuracy and speed of the
    # candidates tested, and the smallest VRAM footprint (3.2 GB).
    ollama_model: str = "bonsai-2:9b"
    # Context window in tokens. Models advertise 256K, but the KV cache for that would not
    # fit in 12 GB of VRAM; 16K is plenty for a chat assistant.
    ollama_num_ctx: int = Field(default=16_384, ge=2_048)
    ollama_temperature: float = Field(default=0.3, ge=0.0, le=2.0)
    # Let the model reason before answering. Slower, sometimes better at multi-step tool use.
    ollama_think: bool = False
    # How long Ollama keeps the model in VRAM after a request (avoids a cold-load delay).
    ollama_keep_alive: str = "30m"
    # Seconds to wait for a reply before treating the LLM as unavailable.
    ollama_timeout: float = Field(default=120.0, gt=0)

    # --- Behaviour ---
    # How many past messages (user + assistant) are sent to the model as context.
    history_messages: int = Field(default=20, ge=0)
    # Safety valve: max model↔tool round trips for a single user message.
    max_tool_rounds: int = Field(default=5, ge=1)

    # --- Home / locale ---
    # IANA timezone name. Used to interpret "6pm", show times, and schedule reminders.
    # (Everything is *stored* in UTC; this only affects input and display.)
    timezone: str = "America/New_York"
    home_name: str = "Orlando, FL"
    home_latitude: float = 28.5384
    home_longitude: float = -81.3789
    # "fahrenheit" or "celsius"
    temperature_unit: str = "fahrenheit"

    # --- Google (Calendar + Tasks) ---
    # OAuth client downloaded from Google Cloud Console (Desktop app type).
    google_client_file: Path = Path("secrets/google_client.json")
    # Created by `uv run python -m jarvis.google.login`. Google skills are disabled until it exists.
    google_token_file: Path = Path("secrets/google_token.json")
    google_calendar_id: str = "primary"
    google_tasklist_id: str = "@default"

    # --- Scheduler ---
    # How often to check for due reminders, in seconds.
    reminder_poll_seconds: float = Field(default=30.0, gt=0)
    # Morning briefing time (local, 24h "HH:MM"); empty string disables it.
    briefing_time: str = Field(default="07:00", pattern=r"^$|^([01]\d|2[0-3]):[0-5]\d$")

    # --- Monitoring ---
    monitor_interval_seconds: float = Field(default=60.0, ge=10)
    # Consecutive failures before alerting, so one blip doesn't page you.
    monitor_fail_threshold: int = Field(default=3, ge=1)
    router_host: str | None = "192.168.86.1"
    # Disk to watch: "/" on Linux; set to "C:\\" on Windows.
    disk_path: str = "/"
    disk_min_free_percent: float = 10.0
    memory_max_percent: float = 92.0
    cpu_max_celsius: float = 85.0
    # Extra things to watch, as JSON: {"name": "https://url" or "host:port", ...}
    # e.g. MONITOR_SERVICES={"Plex": "http://192.168.86.20:32400/identity",
    #                        "NAS": "192.168.86.30:445"}
    monitor_services: dict[str, str] = Field(default_factory=dict)

    # --- Voice (live calls from the phone; needs `uv sync --extra voice` and an NVIDIA GPU) ---
    voice_enabled: bool = False
    # Bind to localhost only; `tailscale serve` exposes it over HTTPS to your tailnet.
    voice_host: str = "127.0.0.1"
    voice_port: int = 8765
    # Access code the web app must present. Generate one with:
    #   uv run python -c "import secrets; print(secrets.token_urlsafe(24))"
    voice_token: SecretStr | None = None
    # The https://<pc>.<tailnet>.ts.net address, so `!voice` can DM you a ready-to-open link.
    voice_public_url: str | None = None
    whisper_model: str = "large-v3-turbo"
    whisper_device: str = "cuda"
    # int8_float16 halves Whisper's GPU memory (~1.2 GB instead of 2.3) at near-equal accuracy.
    whisper_compute_type: str = "int8_float16"
    tts_model: str = "Qwen/Qwen3-TTS-12Hz-1.7B-Base"
    # Sampling randomness (the library default). Lower measured no steadier, and changed the voice.
    tts_temperature: float = Field(default=0.9, gt=0.0, le=1.5)
    models_dir: Path = Path("models")

    # --- Brain API (when the voice server runs on a different machine than the brain) ---
    # On the brain's machine: set a token to start the API (localhost; publish it with
    # `tailscale serve`). On the voice machine: the same token plus the brain's URL.
    brain_api_token: SecretStr | None = None
    brain_api_port: int = 8766
    brain_url: str | None = None
    # The hub (laptop side): the PC's network card address for Wake-on-LAN, and a separate
    # code my other projects use to post events (it can only post, nothing else).
    pc_mac: str | None = None
    hub_events_token: SecretStr | None = None
    # The hub's own address on the tailnet (https://<laptop>.<tailnet>.ts.net:8443), for links
    # that come back to it, like Spotify's login.
    hub_public_url: str | None = None

    # --- Spotify (Premium; see jarvis/spotify/__init__.py for the one-time setup) ---
    spotify_client_id: str | None = None
    spotify_token_file: Path = Path("secrets/spotify_token.json")

    # --- Storage / logging ---
    db_path: Path = Path("data/jarvis.db")
    log_level: str = "INFO"

    @model_validator(mode="after")
    def _voice_needs_token(self) -> "Settings":
        if self.voice_enabled and not (self.voice_token and self.voice_token.get_secret_value()):
            raise ValueError("VOICE_ENABLED=true needs VOICE_TOKEN (an access code) in .env")
        return self
