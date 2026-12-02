"""Individual health checks.

Each check answers one question and returns a CheckResult:
  * ok=True   — healthy
  * ok=False  — a problem (the monitor alerts after several in a row)
  * ok=None   — can't tell / not applicable (e.g. no battery on a desktop, or the gaming PC
                is simply switched off). Never alerts and doesn't reset the failure count.
"""

import asyncio
import contextlib
import errno
import logging
import platform
import shutil
from dataclasses import dataclass
from typing import Protocol

import httpx
import psutil

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class CheckResult:
    ok: bool | None
    detail: str


class Check(Protocol):
    name: str

    async def run(self) -> CheckResult: ...


# --- network ---


async def tcp_probe(host: str, port: int, wait_seconds: float = 3.0) -> str:
    """'open', 'refused' (host up, nothing listening), or 'unreachable' (no answer)."""
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), wait_seconds)
    except ConnectionRefusedError:
        return "refused"
    except OSError as exc:
        # Windows reports a refused connection as WinError 10061 rather than ECONNREFUSED.
        if exc.errno == errno.ECONNREFUSED or getattr(exc, "winerror", None) == 10061:
            return "refused"
        return "unreachable"
    except TimeoutError:
        return "unreachable"
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()
    return "open"


class InternetCheck:
    """Internet is up if any well-known server accepts a connection."""

    name = "Internet"

    def __init__(self, targets: list[tuple[str, int]]) -> None:
        self.targets = targets

    async def run(self) -> CheckResult:
        results = await asyncio.gather(*(tcp_probe(h, p) for h, p in self.targets))
        if "open" in results:
            return CheckResult(True, "online")
        return CheckResult(False, "can't reach the internet")


class PingCheck:
    """ICMP ping via the system `ping` command (raw sockets would need admin/root)."""

    def __init__(self, name: str, host: str) -> None:
        self.name = name
        self.host = host

    async def run(self) -> CheckResult:
        count_flag = "-n" if platform.system() == "Windows" else "-c"
        timeout_flag = ["-w", "2000"] if platform.system() == "Windows" else ["-W", "2"]
        proc = await asyncio.create_subprocess_exec(
            "ping", count_flag, "1", *timeout_flag, self.host,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        ok = await proc.wait() == 0
        return CheckResult(ok, "reachable" if ok else f"no reply from {self.host}")


class TcpCheck:
    def __init__(self, name: str, host: str, port: int) -> None:
        self.name = name
        self.host = host
        self.port = port

    async def run(self) -> CheckResult:
        state = await tcp_probe(self.host, self.port)
        if state == "open":
            return CheckResult(True, "listening")
        return CheckResult(False, f"{self.host}:{self.port} {state}")


class HttpCheck:
    """Healthy if the URL answers with a non-5xx status."""

    def __init__(self, name: str, url: str, http: httpx.AsyncClient) -> None:
        self.name = name
        self.url = url
        self.http = http

    async def run(self) -> CheckResult:
        try:
            resp = await self.http.get(self.url, timeout=10, follow_redirects=True)
        except httpx.HTTPError as exc:
            return CheckResult(False, f"no response ({type(exc).__name__})")
        if resp.status_code >= 500:
            return CheckResult(False, f"HTTP {resp.status_code}")
        return CheckResult(True, f"HTTP {resp.status_code}")


class OllamaCheck:
    """Ollama on the gaming PC.

    The PC being switched off is normal and must not alert. So: if the PC doesn't answer at
    all, the result is "unknown" (None); only "PC is on but Ollama refuses connections"
    counts as a problem.
    """

    name = "Ollama (gaming PC)"

    def __init__(self, base_url: str) -> None:
        url = httpx.URL(base_url)
        self.host = url.host
        self.port = url.port or 11434

    async def run(self) -> CheckResult:
        state = await tcp_probe(self.host, self.port)
        if state == "open":
            return CheckResult(True, "running")
        if state == "refused":
            return CheckResult(False, "the PC is on but Ollama isn't running")
        return CheckResult(None, "PC is off or asleep")


# --- this machine ---


class DiskCheck:
    def __init__(self, path: str, min_free_percent: float) -> None:
        self.name = f"Disk space ({path})"
        self.path = path
        self.min_free_percent = min_free_percent

    async def run(self) -> CheckResult:
        usage = shutil.disk_usage(self.path)
        free_pct = usage.free / usage.total * 100
        detail = f"{free_pct:.0f}% free ({usage.free / 1e9:.1f} GB)"
        return CheckResult(free_pct >= self.min_free_percent, detail)


class MemoryCheck:
    name = "Memory"

    def __init__(self, max_used_percent: float) -> None:
        self.max_used_percent = max_used_percent

    async def run(self) -> CheckResult:
        mem = psutil.virtual_memory()
        detail = f"{mem.percent:.0f}% used ({mem.available / 1e9:.1f} GB available)"
        return CheckResult(mem.percent <= self.max_used_percent, detail)


class CpuTemperatureCheck:
    name = "CPU temperature"

    def __init__(self, max_celsius: float) -> None:
        self.max_celsius = max_celsius

    async def run(self) -> CheckResult:
        read = getattr(psutil, "sensors_temperatures", None)  # Linux only
        temps = read() if read else {}
        readings = [t.current for entries in temps.values() for t in entries if t.current]
        if not readings:
            return CheckResult(None, "no temperature sensor available")
        hottest = max(readings)
        return CheckResult(hottest <= self.max_celsius, f"{hottest:.0f}°C")


class PowerCheck:
    """On a laptop server, switching to battery almost always means a power cut."""

    name = "Mains power"
    fail_threshold = 1  # a power cut is worth knowing about straight away

    async def run(self) -> CheckResult:
        battery = psutil.sensors_battery()
        if battery is None:
            return CheckResult(None, "no battery (desktop)")
        if battery.power_plugged:
            return CheckResult(True, f"plugged in, battery {battery.percent:.0f}%")
        mins = battery.secsleft // 60 if battery.secsleft and battery.secsleft > 0 else None
        left = f", about {mins} min left" if mins else ""
        return CheckResult(False, f"running on battery ({battery.percent:.0f}%{left})")
