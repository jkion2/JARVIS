"""Application settings, loaded from environment variables / the `.env` file.

pydantic-settings reads each field from an env var of the same name (case-insensitive),
validates its type, and fails fast at startup if a required secret is missing — much
better than discovering a typo'd variable name when the bot first tries to use it.
"""

from pathlib import Path

from pydantic import Field, SecretStr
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

    # --- Storage / logging ---
    db_path: Path = Path("data/jarvis.db")
    log_level: str = "INFO"
