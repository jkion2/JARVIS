"""The morning briefing: weather, calendar, tasks, reminders and system status in one DM.

Built from a template, not by the LLM: the briefing must arrive even when the GPU PC is off
at 7am. Each section is fetched independently, so if Google is down the briefing still
comes, with that section marked unavailable.

It's sent once per day. The date it was last sent is stored, so a restart won't send a
second copy, and if JARVIS was down at 7:00 it catches up when it starts (until noon).
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from datetime import time as Time

from jarvis.clock import fmt_time
from jarvis.monitoring import Monitor
from jarvis.skills import SkillContext
from jarvis.skills.builtin.google_calendar import ListEvents, ListEventsParams
from jarvis.skills.builtin.google_tasks import ListTasks
from jarvis.skills.builtin.weather import GetWeather, WeatherParams

log = logging.getLogger(__name__)

LAST_SENT_KEY = "briefing_last_sent_date"
CATCH_UP = timedelta(hours=5)  # don't send a "morning" briefing in the evening
MAX_TASKS = 8


async def build_briefing(ctx: SkillContext, monitor: Monitor | None) -> str:
    now = ctx.clock.now()
    sections = await asyncio.gather(
        _section("Weather", _weather(ctx)),
        _section("Calendar", _calendar(ctx)),
        _section("Tasks", _tasks(ctx)),
        _section("Reminders today", _reminders_today(ctx)),
    )
    parts = [f"☀️ **Good morning! {now:%A, %B} {now.day}**", *[s for s in sections if s]]
    problems = monitor.problems() if monitor else []
    if problems:
        parts.append("**⚠️ Problems:**\n" + "\n".join(f"- {p}" for p in problems))
    return "\n\n".join(parts)


async def _section(title: str, content: Awaitable[str | None]) -> str | None:
    try:
        body = await content
    except Exception as exc:
        log.warning("Briefing section %s failed: %s", title, exc)
        body = "_unavailable right now_"
    return f"**{title}:**\n{body}" if body else None


async def _weather(ctx: SkillContext) -> str:
    text = await GetWeather(ctx).run(WeatherParams(days=1))
    return "\n".join(text.splitlines()[1:])  # drop the "Weather for ..." header


async def _calendar(ctx: SkillContext) -> str | None:
    if ctx.google is None:
        return None
    text = await ListEvents(ctx).run(ListEventsParams())
    if text.startswith("No events"):
        return "Nothing scheduled."
    return "\n".join(
        line.replace(f"{ctx.clock.now():%a %b %d} ", "") for line in text.splitlines()[1:]
    )


async def _tasks(ctx: SkillContext) -> str | None:
    if ctx.google is None:
        return None
    text = await ListTasks(ctx).run(ListTasks.Params())
    lines = text.splitlines()[1:]
    if not lines:
        return "All clear."
    extra = f"\n…and {len(lines) - MAX_TASKS} more" if len(lines) > MAX_TASKS else ""
    return "\n".join(lines[:MAX_TASKS]) + extra


async def _reminders_today(ctx: SkillContext) -> str | None:
    end_of_day = datetime.combine(ctx.clock.now().date() + timedelta(days=1), Time(), ctx.clock.tz)
    todays = [r for r in await ctx.db.pending_reminders(ctx.owner_id) if r.due_at < end_of_day]
    if not todays:
        return None
    return "\n".join(f"- {fmt_time(r.due_at, ctx.clock)}: {r.text}" for r in todays)


class BriefingScheduler:
    def __init__(
        self,
        ctx: SkillContext,
        monitor: Monitor | None,
        notify: Callable[[int, str], Awaitable[None]],
        at: Time,
    ) -> None:
        self.ctx = ctx
        self.monitor = monitor
        self.notify = notify
        self.at = at

    async def run_once(self) -> bool:
        """Send today's briefing if it's due and hasn't been sent. Returns True if sent."""
        now = self.ctx.clock.now()
        today = now.date().isoformat()
        scheduled = datetime.combine(now.date(), self.at, self.ctx.clock.tz)
        # Due from the scheduled time until CATCH_UP late (in case JARVIS was down at 7:00).
        if not scheduled <= now < scheduled + CATCH_UP:
            return False
        if await self.ctx.db.kv_get(LAST_SENT_KEY) == today:
            return False
        await self.send_now()
        await self.ctx.db.kv_set(LAST_SENT_KEY, today)
        return True

    async def send_now(self) -> None:
        text = await build_briefing(self.ctx, self.monitor)
        await self.notify(self.ctx.owner_id, text)
        log.info("Sent morning briefing")
