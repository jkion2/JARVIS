"""Regression tests: an unreachable Ollama must surface as LLMUnavailableError / False.

Port 9 ("discard") on localhost has nothing listening, so connections are refused fast.
"""

import pytest

from jarvis.llm import ChatMessage, LLMUnavailableError
from jarvis.llm.ollama_provider import OllamaProvider


def offline_provider() -> OllamaProvider:
    return OllamaProvider(
        host="http://127.0.0.1:9",
        model="none",
        num_ctx=2048,
        temperature=0.0,
        think=False,
        keep_alive="1m",
        timeout=5,
    )


async def test_unreachable_server_is_not_available() -> None:
    assert await offline_provider().is_available() is False


async def test_unreachable_server_raises_llm_unavailable() -> None:
    with pytest.raises(LLMUnavailableError):
        await offline_provider().chat([ChatMessage(role="user", content="hi")], [])
