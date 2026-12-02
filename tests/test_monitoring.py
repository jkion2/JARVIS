import asyncio
from collections import namedtuple

import httpx
import pytest

from jarvis.alerts import AlertManager
from jarvis.memory import Database
from jarvis.monitoring import CheckResult, Monitor
from jarvis.monitoring import checks as checks_mod
from jarvis.monitoring.checks import (
    DiskCheck,
    HttpCheck,
    OllamaCheck,
    PowerCheck,
    tcp_probe,
)
from jarvis.monitoring.setup import parse_service
from tests.conftest import OWNER, FakeClock


class ScriptedCheck:
    """Returns the given results in order."""

    def __init__(self, name: str, results: list[bool | None]) -> None:
        self.name = name
        self.results = list(results)

    async def run(self) -> CheckResult:
        ok = self.results.pop(0)
        return CheckResult(ok, "fine" if ok else "broken")


async def make_monitor(db: Database, clock: FakeClock, *checks) -> tuple[Monitor, list[str]]:
    sent: list[str] = []

    async def notify(user_id: int, text: str) -> None:
        sent.append(text)

    return Monitor(list(checks), AlertManager(db, clock, notify, OWNER), clock, 3), sent


async def test_alert_only_after_threshold_and_once(db: Database, clock: FakeClock) -> None:
    check = ScriptedCheck("Internet", [False, False, False, False, False])
    monitor, sent = await make_monitor(db, clock, check)
    for _ in range(2):
        await monitor.run_once()
    assert sent == []  # two failures: could be a blip
    await monitor.run_once()
    assert sent == ["🔴 **Internet**: broken"]
    await monitor.run_once()
    await monitor.run_once()
    assert len(sent) == 1  # no repeats while it stays down
    assert monitor.problems() == ["Internet: broken"]


async def test_recovery_message_includes_duration(db: Database, clock: FakeClock) -> None:
    monitor, sent = await make_monitor(db, clock, ScriptedCheck("Router", [False] * 3 + [True]))
    for _ in range(3):
        await monitor.run_once()
    clock.advance(minutes=25)
    await monitor.run_once()
    assert sent[-1] == "🟢 **Router** is back (fine). Was down 25 min."
    assert monitor.problems() == []


async def test_blip_resets_failure_count(db: Database, clock: FakeClock) -> None:
    check = ScriptedCheck("Internet", [False, False, True, False, False])
    monitor, sent = await make_monitor(db, clock, check)
    for _ in range(5):
        await monitor.run_once()
    assert sent == []


async def test_unknown_results_never_alert(db: Database, clock: FakeClock) -> None:
    monitor, sent = await make_monitor(db, clock, ScriptedCheck("PC", [None] * 5))
    for _ in range(5):
        await monitor.run_once()
    assert sent == []
    assert "⚪ PC" in monitor.summary()


async def test_per_check_threshold(db: Database, clock: FakeClock) -> None:
    check = ScriptedCheck("Mains power", [False])
    check.fail_threshold = 1  # type: ignore[attr-defined]
    monitor, sent = await make_monitor(db, clock, check)
    await monitor.run_once()
    assert len(sent) == 1


async def test_crashing_check_is_contained(db: Database, clock: FakeClock) -> None:
    class Boom:
        name = "Boom"

        async def run(self) -> CheckResult:
            raise RuntimeError("bug")

    monitor, sent = await make_monitor(db, clock, Boom(), ScriptedCheck("Ok", [True]))
    await monitor.run_once()
    assert "🟢 Ok" in monitor.summary() and "check error" in monitor.summary()


# --- individual checks ---


async def test_tcp_probe_open_and_refused() -> None:
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        assert await tcp_probe("127.0.0.1", port) == "open"
    assert await tcp_probe("127.0.0.1", port) == "refused"  # server closed


@pytest.mark.parametrize(
    ("state", "expected"),
    [("open", True), ("refused", False), ("unreachable", None)],
)
async def test_ollama_check_ignores_pc_being_off(monkeypatch, state, expected) -> None:
    async def fake_probe(host: str, port: int, wait_seconds: float = 3.0) -> str:
        assert (host, port) == ("192.168.86.50", 11434)
        return state

    monkeypatch.setattr(checks_mod, "tcp_probe", fake_probe)
    result = await OllamaCheck("http://192.168.86.50:11434").run()
    assert result.ok is expected


async def test_power_check(monkeypatch) -> None:
    Battery = namedtuple("Battery", "percent secsleft power_plugged")
    monkeypatch.setattr(checks_mod.psutil, "sensors_battery", lambda: Battery(80, 5400, False))
    result = await PowerCheck().run()
    assert result.ok is False and "about 90 min left" in result.detail

    monkeypatch.setattr(checks_mod.psutil, "sensors_battery", lambda: None)
    assert (await PowerCheck().run()).ok is None  # desktop: not applicable


async def test_disk_check(tmp_path) -> None:
    assert (await DiskCheck(str(tmp_path), 0).run()).ok is True
    assert (await DiskCheck(str(tmp_path), 100.1).run()).ok is False


async def test_http_check() -> None:
    responses = iter([httpx.Response(200), httpx.Response(503)])
    transport = httpx.MockTransport(lambda req: next(responses))
    async with httpx.AsyncClient(transport=transport) as http:
        check = HttpCheck("Site", "https://example.test", http)
        assert (await check.run()).ok is True
        assert (await check.run()).ok is False


async def test_parse_service() -> None:
    async with httpx.AsyncClient() as http:
        assert isinstance(parse_service("Site", "https://example.test", http), HttpCheck)
        tcp = parse_service("NAS", "192.168.86.30:445", http)
        assert (tcp.host, tcp.port) == ("192.168.86.30", 445)  # type: ignore[attr-defined]
        with pytest.raises(ValueError):
            parse_service("Bad", "just-a-host", http)
