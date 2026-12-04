"""Voice-only mode for the GPU PC: `uv run python -m jarvis.voice`.

Runs speech recognition and synthesis here, and sends what you say to the brain on the
always-on server (BRAIN_URL), so phone calls and Discord share one memory.
"""

import asyncio
import logging
import sys

import httpx
from pydantic import ValidationError

from jarvis.config import Settings
from jarvis.voice.server import Reply, VoiceServer
from jarvis.voice.stt import WhisperSTT
from jarvis.voice.tts import QwenTTS

log = logging.getLogger("jarvis.voice")

UNREACHABLE = "I can't reach my home server right now, so I can't think. Check that it's on."
OFFLINE = "My brain is offline right now. The language model on your PC isn't responding."


def remote_brain(http: httpx.AsyncClient, url: str, token: str):
    async def respond(text: str) -> str | Reply:
        try:
            resp = await http.post(
                f"{url.rstrip('/')}/respond",
                json={"text": text, "spoken": True},
                headers={"Authorization": f"Bearer {token}"},
            )
        except httpx.HTTPError as exc:
            log.warning("Brain unreachable: %s", exc)
            return UNREACHABLE
        if resp.status_code == 503:
            return OFFLINE
        resp.raise_for_status()
        body = resp.json()
        return Reply(str(body["reply"]), body.get("action"))

    return respond


def remote_cancel(http: httpx.AsyncClient, url: str, token: str):
    """Tell the brain to stop the request it's working on (sir said "stop")."""

    async def cancel() -> None:
        try:
            await http.post(
                f"{url.rstrip('/')}/cancel", headers={"Authorization": f"Bearer {token}"}
            )
        except httpx.HTTPError as exc:
            log.warning("Couldn't cancel on the brain: %s", exc)

    return cancel


HOTWORDS_MAX_CHARS = 400  # Whisper's prompt is short; the most recently seen names first
LEXICON_REFRESH_SECONDS = 600


async def keep_names_fresh(stt: WhisperSTT, http: httpx.AsyncClient, url: str, token: str):
    """Teach Whisper sir's names (from the brain's lexicon), and keep them current."""
    while True:
        try:
            resp = await http.get(
                f"{url.rstrip('/')}/lexicon", headers={"Authorization": f"Bearer {token}"}
            )
            resp.raise_for_status()
            words, size = [], 0
            for name in resp.json().get("names", []):
                size += len(name) + 2
                if size > HOTWORDS_MAX_CHARS:
                    break
                words.append(name)
            stt.hotwords = ", ".join(words) or None
            log.info("Whisper now expects %d of sir's names", len(words))
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("Couldn't fetch sir's names: %s", exc)
        await asyncio.sleep(LEXICON_REFRESH_SECONDS)


def remote_warmup(http: httpx.AsyncClient, url: str, token: str):
    async def warmup() -> None:
        try:
            await http.post(
                f"{url.rstrip('/')}/warmup", headers={"Authorization": f"Bearer {token}"}
            )
        except httpx.HTTPError as exc:
            log.warning("Brain warm-up failed: %s", exc)

    return warmup


async def run(settings: Settings) -> None:
    if not (settings.brain_url and settings.brain_api_token and settings.voice_token):
        sys.exit("Voice-only mode needs BRAIN_URL, BRAIN_API_TOKEN and VOICE_TOKEN in .env")
    stt = WhisperSTT(
        settings.whisper_model,
        settings.whisper_device,
        settings.models_dir,
        settings.whisper_compute_type,
    )
    tts = QwenTTS(settings.tts_model, settings.tts_temperature)
    log.info("Loading speech models...")
    await asyncio.gather(asyncio.to_thread(stt.load), asyncio.to_thread(tts.load))
    async with httpx.AsyncClient(timeout=settings.ollama_timeout) as http:
        brain_token = settings.brain_api_token.get_secret_value()
        server = VoiceServer(
            stt, tts, remote_brain(http, settings.brain_url, brain_token),
            settings.voice_token.get_secret_value(), settings.voice_host, settings.voice_port,
            on_call_start=remote_warmup(http, settings.brain_url, brain_token),
            on_cancel=remote_cancel(http, settings.brain_url, brain_token),
        )  # fmt: skip
        await server.start()
        names = asyncio.create_task(keep_names_fresh(stt, http, settings.brain_url, brain_token))
        log.info("Voice-only mode: brain at %s", settings.brain_url)
        try:
            await asyncio.Event().wait()  # run until Ctrl+C
        finally:
            names.cancel()
            await server.stop()


def main() -> None:
    try:
        settings = Settings()  # type: ignore[call-arg]
    except ValidationError as exc:
        sys.exit(f"Configuration error - check your .env file:\n{exc}")
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        asyncio.run(run(settings))
    except KeyboardInterrupt:
        log.info("Shutting down")


if __name__ == "__main__":
    main()
