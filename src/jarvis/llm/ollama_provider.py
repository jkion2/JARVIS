"""LLM provider backed by a local Ollama server (running on the GPU PC)."""

import logging
from typing import Any

import httpx
import ollama

from jarvis.llm.base import ChatMessage, LLMResponse, LLMUnavailableError, ToolCall, ToolSpec, Usage

log = logging.getLogger(__name__)


STRUCTURED_MAX_TOKENS = 1024


class OllamaProvider:
    name = "ollama"

    def __init__(
        self,
        *,
        host: str,
        model: str,
        num_ctx: int,
        temperature: float,
        think: bool,
        keep_alive: str,
        timeout: float,
    ) -> None:
        self.model = model
        self._client = ollama.AsyncClient(host=host, timeout=timeout)
        self._options = {"num_ctx": num_ctx, "temperature": temperature}
        self._think = think
        self._keep_alive = keep_alive

    async def chat(
        self,
        messages: list[ChatMessage],
        tools: list[ToolSpec],
        *,
        schema: dict[str, Any] | None = None,
    ) -> LLMResponse:
        try:
            response = await self._client.chat(
                model=self.model,
                messages=[_to_ollama_message(m) for m in messages],
                tools=[_to_ollama_tool(t) for t in tools] or None,
                format=schema,
                think=self._think,
                # A JSON answer is short; capped so a model that loops can't run for minutes.
                options={**self._options, "num_predict": STRUCTURED_MAX_TOKENS}
                if schema
                else self._options,
                keep_alive=self._keep_alive,
            )
        except (ConnectionError, httpx.HTTPError) as exc:
            # The PC is off/asleep or Ollama isn't running. Note: the ollama library turns
            # "connection refused" into the *built-in* ConnectionError, while timeouts and
            # other transport failures surface as httpx errors — so we catch both.
            raise LLMUnavailableError(f"Can't reach Ollama: {exc!r}") from exc
        except ollama.ResponseError as exc:
            # Ollama answered with an error, e.g. the model isn't pulled.
            raise LLMUnavailableError(f"Ollama error ({exc.status_code}): {exc.error}") from exc

        msg = response.message
        tool_calls = tuple(
            ToolCall(name=tc.function.name, arguments=dict(tc.function.arguments or {}))
            for tc in (msg.tool_calls or [])
        )
        usage = Usage(
            prompt_tokens=response.prompt_eval_count or 0,
            completion_tokens=response.eval_count or 0,
        )
        log.debug("ollama usage: %s, tool_calls=%d", usage, len(tool_calls))
        return LLMResponse(
            message=ChatMessage(role="assistant", content=msg.content or "", tool_calls=tool_calls),
            usage=usage,
        )

    async def is_available(self) -> bool:
        try:
            listing = await self._client.list()
        except (ConnectionError, httpx.HTTPError, ollama.ResponseError):
            return False
        return any(m.model == self.model for m in listing.models)


def _to_ollama_message(m: ChatMessage) -> dict[str, Any]:
    out: dict[str, Any] = {"role": m.role, "content": m.content}
    if m.tool_calls:
        out["tool_calls"] = [
            {"function": {"name": tc.name, "arguments": tc.arguments}} for tc in m.tool_calls
        ]
    if m.tool_name:
        out["tool_name"] = m.tool_name
    if m.images:
        out["images"] = list(m.images)
    return out


def _to_ollama_tool(t: ToolSpec) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {"name": t.name, "description": t.description, "parameters": t.parameters},
    }
