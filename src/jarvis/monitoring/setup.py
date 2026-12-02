"""Builds the list of checks from settings."""

import httpx

from jarvis.config import Settings
from jarvis.monitoring.checks import (
    Check,
    CpuTemperatureCheck,
    DiskCheck,
    HttpCheck,
    InternetCheck,
    MemoryCheck,
    OllamaCheck,
    PingCheck,
    PowerCheck,
    TcpCheck,
)

# Cloudflare and Google DNS: if neither answers, the internet is down for us.
INTERNET_TARGETS = [("1.1.1.1", 443), ("8.8.8.8", 53)]


def build_checks(settings: Settings, http: httpx.AsyncClient) -> list[Check]:
    checks: list[Check] = [InternetCheck(INTERNET_TARGETS)]
    if settings.router_host:
        checks.append(PingCheck("Router", settings.router_host))
    checks += [
        OllamaCheck(settings.ollama_host),
        PowerCheck(),
        DiskCheck(settings.disk_path, settings.disk_min_free_percent),
        MemoryCheck(settings.memory_max_percent),
        CpuTemperatureCheck(settings.cpu_max_celsius),
    ]
    for name, target in settings.monitor_services.items():
        checks.append(parse_service(name, target, http))
    return checks


def parse_service(name: str, target: str, http: httpx.AsyncClient) -> Check:
    if target.startswith(("http://", "https://")):
        return HttpCheck(name, target, http)
    host, sep, port = target.rpartition(":")
    if not sep or not port.isdigit():
        raise ValueError(f"MONITOR_SERVICES[{name!r}]: expected a URL or host:port, got {target!r}")
    return TcpCheck(name, host, int(port))
