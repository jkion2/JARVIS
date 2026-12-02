"""System status and alert muting, controlled by talking to JARVIS."""

from datetime import datetime, timedelta
from datetime import time as Time

from pydantic import BaseModel, Field, field_validator, model_validator

from jarvis.alerts import AlertManager
from jarvis.clock import fmt_local
from jarvis.monitoring import Monitor
from jarvis.skills import NoParams, Skill, SkillContext
from jarvis.skills.common import TIME_PATTERN, normalize_time


class AlertSkill(Skill):
    @classmethod
    def is_enabled(cls, ctx: SkillContext) -> bool:
        return ctx.alerts is not None

    @property
    def alerts(self) -> AlertManager:
        assert self.ctx.alerts is not None
        return self.ctx.alerts


class MuteParams(BaseModel):
    until: str | None = Field(
        default=None,
        pattern=TIME_PATTERN,
        description="24-hour local time to mute until, e.g. 'until 7am' -> '07:00'. "
        "Use this OR minutes.",
    )
    minutes: int | None = Field(
        default=None,
        ge=1,
        le=7 * 24 * 60,
        description="Mute for this many minutes, e.g. 'for 2 hours' -> 120. Use this OR until.",
    )

    _normalize = field_validator("until", mode="before")(normalize_time)

    @model_validator(mode="after")
    def exactly_one(self) -> "MuteParams":
        if (self.until is None) == (self.minutes is None):
            raise ValueError("Provide exactly one of 'until' or 'minutes'")
        return self


class MuteAlerts(AlertSkill):
    name = "mute_alerts"
    description = (
        "Mute system alerts (outages, low disk, etc.) until a time or for a duration. "
        "Alerts that happen meanwhile are saved and sent as a summary afterwards. "
        "Reminders and the morning briefing are not muted."
    )
    Params = MuteParams

    async def run(self, params: MuteParams) -> str:
        clock = self.ctx.clock
        now = clock.now()
        if params.minutes is not None:
            until = now + timedelta(minutes=params.minutes)
        else:
            assert params.until is not None
            hour, minute = map(int, params.until.split(":"))
            until = datetime.combine(now.date(), Time(hour, minute), clock.tz)
            if until <= now:
                until += timedelta(days=1)  # "until 7am" said at night means tomorrow
        await self.alerts.mute(until)
        return f"Alerts muted until {fmt_local(until, clock)}."


class UnmuteAlerts(AlertSkill):
    name = "unmute_alerts"
    description = "Turn system alerts back on now, and send any that were held while muted."
    Params = NoParams

    async def run(self, params: NoParams) -> str:
        await self.alerts.unmute()
        return "Alerts are on again."


class SystemStatus(Skill):
    name = "system_status"
    description = (
        "Report the health of the user's systems: internet, router, the gaming PC's Ollama, "
        "power, disk, memory, CPU temperature and any watched services. Use for "
        "'is everything ok?', 'any problems?', 'is the internet down?'."
    )
    Params = NoParams

    @classmethod
    def is_enabled(cls, ctx: SkillContext) -> bool:
        return ctx.monitor is not None

    async def run(self, params: NoParams) -> str:
        monitor: Monitor = self.ctx.monitor  # type: ignore[assignment]
        text = monitor.summary()
        if self.ctx.alerts and (until := await self.ctx.alerts.muted_until()):
            text += f"\n(Alerts are muted until {fmt_local(until, self.ctx.clock)}.)"
        return text
