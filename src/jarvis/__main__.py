"""Entry point: `uv run jarvis` (or `python -m jarvis`). Wires all the pieces together."""

import asyncio
import logging
import sys

import httpx
from pydantic import ValidationError

from jarvis import __version__
from jarvis.bot import JarvisBot
from jarvis.brain import Brain
from jarvis.clock import Clock
from jarvis.config import Settings
from jarvis.google import GoogleAuth, GoogleClient
from jarvis.llm.ollama_provider import OllamaProvider
from jarvis.memory import Database
from jarvis.scheduler import ReminderScheduler
from jarvis.skills import SkillContext, SkillRegistry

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
            ctx = SkillContext(
                owner_id=settings.allowed_user_id,
                db=db,
                http=http,
                clock=clock,
                settings=settings,
                google=google,
            )
            brain = Brain(
                llm,
                db,
                SkillRegistry.discover(ctx),
                clock,
                home=settings.home_name,
                history_messages=settings.history_messages,
                max_tool_rounds=settings.max_tool_rounds,
            )

            # The scheduler needs the bot (to send DMs) and the bot starts the scheduler,
            # so the job is a closure that looks up `bot` when it runs.
            async def reminder_job() -> None:
                await ReminderScheduler(
                    db, clock, bot.notify, settings.reminder_poll_seconds
                ).run_forever()

            bot = JarvisBot(brain, settings.allowed_user_id, background_jobs=[reminder_job])
            async with bot:
                await bot.start(settings.discord_token.get_secret_value())
    finally:
        await db.close()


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
