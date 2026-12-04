"""JARVIS's link to sir's PC: projects, what's running, the screen, and (with a yes) actions.

The brain lives on the laptop; the PC agent (jarvis.pc.agent, run by the JARVIS desktop app)
dials in to the hub over a WebSocket, so the PC opens no ports. Over that socket:

    laptop → PC   {"id": n, "op": "projects", "params": {...}}
    PC → laptop   {"id": n, "ok": true, "result": ...}   or   {"id": n, "ok": false, "error": "..."}

Ops are listed in jarvis.pc.agent.OPS. Nothing runs on the PC except those.
"""

import asyncio
import itertools
import json
import logging
from typing import Any

from aiohttp import WSMsgType, web

log = logging.getLogger(__name__)


class PCUnavailableError(Exception):
    """The PC isn't connected (asleep, off, or the JARVIS app isn't running)."""


class PCError(Exception):
    """The PC agent tried and failed (the message is safe to show)."""


class PCBridge:
    def __init__(self) -> None:
        self._ws: web.WebSocketResponse | None = None
        self._waiting: dict[int, asyncio.Future[Any]] = {}
        self._ids = itertools.count(1)

    @property
    def connected(self) -> bool:
        return self._ws is not None and not self._ws.closed

    async def serve(self, ws: web.WebSocketResponse) -> None:
        """Run one agent connection until it drops. A new connection replaces the old one."""
        if self._ws and not self._ws.closed:
            await self._ws.close()
        self._ws = ws
        log.info("PC agent connected")
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                reply = json.loads(msg.data)
                future = self._waiting.pop(reply.get("id"), None)
                if future and not future.done():
                    if reply.get("ok"):
                        future.set_result(reply.get("result"))
                    else:
                        future.set_exception(PCError(str(reply.get("error", "failed"))))
        finally:
            if self._ws is ws:
                self._ws = None
                for future in self._waiting.values():
                    if not future.done():
                        future.set_exception(PCUnavailableError("The PC disconnected."))
                self._waiting.clear()
            log.info("PC agent disconnected")

    async def call(self, op: str, wait: float = 20, **params: Any) -> Any:
        ws = self._ws
        if ws is None or ws.closed:
            raise PCUnavailableError("The PC isn't connected (asleep, off, or JARVIS isn't open).")
        request_id = next(self._ids)
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._waiting[request_id] = future
        try:
            await ws.send_json({"id": request_id, "op": op, "params": params})
            return await asyncio.wait_for(future, wait)
        except TimeoutError as exc:
            raise PCError(f"The PC took too long to answer ({op}).") from exc
        finally:
            self._waiting.pop(request_id, None)
