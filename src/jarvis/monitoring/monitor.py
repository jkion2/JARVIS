"""Runs health checks on a schedule and alerts on state changes.

Alerting rules (the point is to be useful, not noisy):
  * A check must fail `fail_threshold` times in a row before it's declared down, so a single
    Wi-Fi blip doesn't page you.
  * You're told once when something goes down and once when it recovers, with how long it
    was down. Not every minute in between.
  * An "unknown" result (ok=None) changes nothing.
"""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from jarvis.alerts import AlertManager
from jarvis.clock import Clock
from jarvis.monitoring.checks import Check, CheckResult

log = logging.getLogger(__name__)


@dataclass
class CheckState:
    down: bool = False
    consecutive_failures: int = 0
    down_since: datetime | None = None
    last: CheckResult | None = field(default=None)


class Monitor:
    def __init__(
        self, checks: list[Check], alerts: AlertManager, clock: Clock, fail_threshold: int
    ) -> None:
        self.checks = checks
        self.alerts = alerts
        self.clock = clock
        self.fail_threshold = fail_threshold
        self.state: dict[str, CheckState] = {c.name: CheckState() for c in checks}

    async def run_once(self) -> None:
        results = await asyncio.gather(*(self._safe_run(c) for c in self.checks))
        for check, result in zip(self.checks, results, strict=True):
            await self._update(check, result)

    async def _safe_run(self, check: Check) -> CheckResult:
        try:
            return await asyncio.wait_for(check.run(), timeout=30)
        except Exception as exc:  # a broken check must not stop the others
            log.exception("Check %s crashed", check.name)
            return CheckResult(None, f"check error: {exc}")

    async def _update(self, check: Check, result: CheckResult) -> None:
        st = self.state[check.name]
        st.last = result
        if result.ok is None:
            return
        now = self.clock.now()
        if result.ok:
            st.consecutive_failures = 0
            if st.down:
                st.down = False
                duration = _human_duration(now - st.down_since) if st.down_since else "a while"
                await self.alerts.send(
                    f"🟢 **{check.name}** is back ({result.detail}). Was down {duration}."
                )
                st.down_since = None
            return
        st.consecutive_failures += 1
        threshold = getattr(check, "fail_threshold", self.fail_threshold)
        if not st.down and st.consecutive_failures >= threshold:
            st.down = True
            st.down_since = now
            await self.alerts.send(f"🔴 **{check.name}**: {result.detail}")

    def problems(self) -> list[str]:
        """Checks currently considered down, for the briefing and status reports."""
        return [
            f"{name}: {st.last.detail if st.last else 'down'}"
            for name, st in self.state.items()
            if st.down
        ]

    def summary(self) -> str:
        lines = []
        for name, st in self.state.items():
            if st.last is None:
                icon, detail = "⏳", "not checked yet"
            elif st.down:
                icon, detail = "🔴", st.last.detail
            elif st.last.ok is None:
                icon, detail = "⚪", st.last.detail
            elif st.last.ok is False:
                icon, detail = "🟡", f"{st.last.detail} (failing, not yet alerted)"
            else:
                icon, detail = "🟢", st.last.detail
            lines.append(f"{icon} {name}: {detail}")
        return "\n".join(lines)


def _human_duration(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    if minutes < 1:
        return "under a minute"
    if minutes < 60:
        return f"{minutes} min"
    hours, mins = divmod(minutes, 60)
    return f"{hours} h {mins} min" if mins else f"{hours} h"
