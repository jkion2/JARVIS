"""Entry point: `uv run jarvis` (or `python -m jarvis`). Wires all the pieces together."""

import asyncio
import logging
import sys

from pydantic import ValidationError

from jarvis.bot import JarvisBot
from jarvis.brain import Brain
from jarvis.config import Settings
from jarvis.llm.ollama_provider import OllamaProvider
from jarvis.memory import Database
from jarvis.skills import SkillRegistry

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

        brain = Brain(
            llm,
            db,
            SkillRegistry.discover(),
            history_messages=settings.history_messages,
            max_tool_rounds=settings.max_tool_rounds,
        )
        bot = JarvisBot(brain, settings.allowed_user_id)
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
