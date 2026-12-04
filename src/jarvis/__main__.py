"""Entry point: `uv run jarvis` (or `python -m jarvis`). Wires all the pieces together."""

import asyncio
import logging
import sys
import time as time_module
from datetime import time as Time
from typing import TYPE_CHECKING

import httpx
from pydantic import SecretStr, ValidationError

from jarvis import __version__
from jarvis.alerts import AlertManager
from jarvis.bot import JarvisBot
from jarvis.brain import Brain
from jarvis.brain_api import BrainAPI
from jarvis.briefing import BriefingScheduler
from jarvis.clock import Clock
from jarvis.config import Settings
from jarvis.google import GoogleAuth, GoogleClient
from jarvis.habits import Habits
from jarvis.hub import Hub
from jarvis.hub.web import HubWebConfig
from jarvis.lexicon import Lexicon, clean_names, names_from_elements
from jarvis.llm import ChatMessage, LLMUnavailableError
from jarvis.llm.ollama_provider import OllamaProvider
from jarvis.memory import Database
from jarvis.monitoring import Monitor
from jarvis.monitoring.setup import build_checks
from jarvis.scheduler import ReminderScheduler, periodic
from jarvis.skills import SkillContext, SkillRegistry
from jarvis.spotify import Spotify

if TYPE_CHECKING:
    from jarvis.voice.server import VoiceServer

log = logging.getLogger("jarvis")


async def run(settings: Settings) -> None:
    db = Database(settings.db_path)
    await db.connect()
    # Everything after connect() sits inside try/finally: aiosqlite runs the connection on
    # a background thread, and an unclosed connection keeps the process from exiting.
    try:
        llm = OllamaProvider(
            host=settings.ollama_host,
            model=settings.ollama_model,
            num_ctx=settings.ollama_num_ctx,
            temperature=settings.ollama_temperature,
            think=settings.ollama_think,
            keep_alive=settings.ollama_keep_alive,
            timeout=settings.ollama_timeout,
        )
        if await llm.is_available():
            log.info("LLM ready: %s via %s", settings.ollama_model, settings.ollama_host)
        else:
            # Not fatal: the bot still runs and tells you the brain is offline.
            log.warning(
                "LLM not reachable or model %r not pulled (host %s)",
                settings.ollama_model,
                settings.ollama_host,
            )

        clock = Clock(settings.timezone)
        async with httpx.AsyncClient(
            timeout=15, headers={"User-Agent": f"jarvis/{__version__}"}
        ) as http:
            google_auth = GoogleAuth(settings.google_token_file)
            if google_auth.exists():
                google: GoogleClient | None = GoogleClient(http, google_auth)
                log.info("Google account connected")
            else:
                google = None
                log.info("Google not connected (run: uv run python -m jarvis.google.login)")

            hub = Hub(db, clock)
            spotify = None
            if settings.spotify_client_id and settings.hub_public_url:
                spotify = Spotify(
                    http,
                    settings.spotify_client_id,
                    settings.hub_public_url.rstrip("/") + "/hub/spotify/callback",
                    settings.spotify_token_file,
                )
                hub.spotify = spotify
                log.info(
                    "Spotify %s", "connected" if spotify.connected else "set up, not logged in"
                )

            # Alerts, reminders and the briefing go to the hub's feed (the main interface)
            # and, as a backup, a Discord DM. The bot needs the brain (and so the skills,
            # alerts and monitor) built first, so it's looked up only when a message is sent.
            def notifier(level: str):
                async def notify(user_id: int, text: str) -> None:
                    title, _, body = text.strip().partition("\n")
                    try:
                        await hub.post("JARVIS", title, body.strip(), level)
                    except Exception:
                        log.exception("Couldn't post to the hub feed")
                    await bot.notify(user_id, text)

                return notify

            notify = notifier("alert")  # alerts and reminders: worth telling sir about

            alerts = AlertManager(db, clock, notify, settings.allowed_user_id)
            monitor = Monitor(
                build_checks(settings, http), alerts, clock, settings.monitor_fail_threshold
            )

            async def vision(question: str, image: bytes) -> str:
                """One look at a picture with the same local model (it can see)."""
                msg = ChatMessage(role="user", content=question, images=(image,))
                return (await llm.chat([msg], [])).message.content.strip()

            lexicon = Lexicon(db)
            habits = Habits(db, clock, llm)

            names_learned_at = [0.0]

            async def learn_names_on_pc() -> None:
                """Read Spotify's and Discord's windows (if open) for names, without
                touching them, so JARVIS knows sir's playlists and servers in advance.
                Checked every minute; runs as soon as the PC connects, then every 30 min."""
                if not hub.pc.connected or time_module.monotonic() - names_learned_at[0] < 1800:
                    return
                names_learned_at[0] = time_module.monotonic()
                for app in ("spotify", "discord"):
                    try:
                        seen = await hub.pc.call("ui_elements", wait=30, app=app)
                        listed = await hub.pc.call("ui_names", wait=30, app=app)
                    except Exception:
                        continue  # not open, or the PC is busy
                    names = names_from_elements(seen["elements"])
                    await lexicon.add_names(names + clean_names(listed))

            ctx = SkillContext(
                owner_id=settings.allowed_user_id,
                db=db,
                http=http,
                clock=clock,
                settings=settings,
                google=google,
                alerts=alerts,
                monitor=monitor,
                pc=hub.pc,
                spotify=spotify,
                vision=vision,
                llm=llm,
                lexicon=lexicon,
                habits=habits,
            )
            brain = Brain(
                llm,
                db,
                SkillRegistry.discover(ctx),
                clock,
                home=settings.home_name,
                history_messages=settings.history_messages,
                max_tool_rounds=settings.max_tool_rounds,
                lexicon=lexicon,
                habits=habits,
            )
            briefing = (
                BriefingScheduler(
                    ctx, monitor, notifier("info"), Time.fromisoformat(settings.briefing_time)
                )
                if settings.briefing_time
                else None
            )

            jobs = [
                periodic(
                    ReminderScheduler(db, clock, notify).run_once,
                    settings.reminder_poll_seconds,
                    "reminders",
                ),
                periodic(alerts.flush, 30, "alert flush"),
                periodic(monitor.run_once, settings.monitor_interval_seconds, "monitor"),
                periodic(learn_names_on_pc, 60, "learning names from the PC"),
                periodic(brain.reflect_if_due, 120, "learning sir's habits"),
            ]
            if briefing:
                jobs.append(periodic(briefing.run_once, 30, "briefing"))

            voice = None
            if settings.voice_enabled:
                # Voice is an add-on: if it can't start, Discord, reminders and alerts still run.
                try:
                    voice = await start_voice(settings, brain)
                except ImportError as exc:
                    log.error(
                        "Voice disabled: its packages aren't installed (%s). "
                        "Run: uv sync --extra voice",
                        exc,
                    )
                except Exception:
                    log.exception("Voice disabled: failed to start")
            brain_api = None
            if settings.brain_api_token:  # the voice server runs on another machine
                brain_api = BrainAPI(
                    brain,
                    settings.allowed_user_id,
                    settings.brain_api_token.get_secret_value(),
                    port=settings.brain_api_port,
                    hub=hub,
                    hub_config=HubWebConfig(
                        voice_url=settings.voice_public_url,
                        voice_token=_secret(settings.voice_token),
                        events_token=_secret(settings.hub_events_token),
                        pc_mac=settings.pc_mac,
                    ),
                )
                await brain_api.start()
            try:
                bot = JarvisBot(
                    brain,
                    settings.allowed_user_id,
                    background_jobs=jobs,
                    briefing=briefing,
                    alerts=alerts,
                    monitor=monitor,
                    voice_link=voice_link(settings),
                )
                async with bot:
                    await bot.start(settings.discord_token.get_secret_value())
            finally:
                if voice:
                    await voice.stop()
                if brain_api:
                    await brain_api.stop()
    finally:
        await db.close()


async def start_voice(settings: Settings, brain: Brain) -> "VoiceServer":
    """Load the speech models (a few seconds) and start the voice web app."""
    # Imported here: these need the optional `voice` extra, which the laptop won't have.
    from jarvis.voice.server import VoiceServer
    from jarvis.voice.stt import WhisperSTT
    from jarvis.voice.tts import QwenTTS

    stt = WhisperSTT(
        settings.whisper_model,
        settings.whisper_device,
        settings.models_dir,
        settings.whisper_compute_type,
    )
    tts = QwenTTS(settings.tts_model, settings.tts_temperature)
    log.info("Loading speech models...")
    await asyncio.gather(asyncio.to_thread(stt.load), asyncio.to_thread(tts.load))

    async def respond(text: str) -> str:
        try:
            return await brain.respond(settings.allowed_user_id, text, spoken=True)
        except LLMUnavailableError:
            return "Sorry, my brain is offline right now. The language model isn't responding."

    assert settings.voice_token is not None  # checked by Settings
    server = VoiceServer(
        stt, tts, respond, settings.voice_token.get_secret_value(),
        settings.voice_host, settings.voice_port,
    )  # fmt: skip
    await server.start()
    return server


def _secret(value: SecretStr | None) -> str | None:
    return value.get_secret_value() if value else None


def voice_link(settings: Settings) -> str | None:
    # The voice server may run on another machine, so this doesn't check VOICE_ENABLED.
    if not (settings.voice_public_url and settings.voice_token):
        return None
    base = settings.voice_public_url.rstrip("/")
    return f"{base}/#token={settings.voice_token.get_secret_value()}"


def main() -> None:
    try:
        settings = Settings()  # type: ignore[call-arg]  # values come from the environment
    except ValidationError as exc:
        print(f"Configuration error - check your .env file:\n{exc}", file=sys.stderr)
        sys.exit(1)

    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    logging.getLogger("discord").setLevel(logging.WARNING)  # very chatty at INFO
    logging.getLogger("httpx").setLevel(logging.WARNING)

    try:
        asyncio.run(run(settings))
    except KeyboardInterrupt:
        log.info("Shutting down")


if __name__ == "__main__":
    main()
