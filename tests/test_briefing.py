from datetime import time as Time
from datetime import timedelta

import httpx

from jarvis.briefing import BriefingScheduler, build_briefing
from jarvis.skills import SkillContext
from tests.conftest import OWNER, FakeClock
from tests.test_skill_weather import FORECAST

# Frozen clock: Wed 2026-12-02 14:30 EST.


def google_handler(req: httpx.Request) -> httpx.Response:
    if "open-meteo" in req.url.host:
        return httpx.Response(200, json=FORECAST)
    if "calendar" in req.url.path:
        return httpx.Response(
            200,
            json={"items": [{"summary": "Dentist",
                             "start": {"dateTime": "2026-12-02T15:00:00-05:00"},
                             "end": {"dateTime": "2026-12-02T16:00:00-05:00"}}]},
        )  # fmt: skip
    return httpx.Response(200, json={"items": [{"id": "a", "title": "Buy milk"}]})


async def test_full_briefing(google_ctx: SkillContext, http_handler) -> None:
    http_handler["fn"] = google_handler
    await google_ctx.db.add_reminder(OWNER, "call mom", google_ctx.clock.now() + timedelta(hours=3))
    await google_ctx.db.add_reminder(
        OWNER, "tomorrow thing", google_ctx.clock.now() + timedelta(days=1)
    )

    text = await build_briefing(google_ctx, monitor=None)

    assert text.startswith("☀️ **Good morning! Wednesday, December 2**")
    assert "partly cloudy, 78°F" in text
    assert "**Calendar:**\n- 3:00 PM–4:00 PM: Dentist" in text
    assert "**Tasks:**\n- Buy milk" in text
    assert "**Reminders today:**\n- 5:30 PM: call mom" in text
    assert "tomorrow thing" not in text


async def test_failed_section_doesnt_break_briefing(google_ctx: SkillContext, http_handler) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if "calendar" in req.url.path:
            return httpx.Response(500, json={"error": {"message": "boom"}})
        return google_handler(req)

    http_handler["fn"] = handler
    text = await build_briefing(google_ctx, monitor=None)
    assert "**Calendar:**\n_unavailable right now_" in text
    assert "**Tasks:**\n- Buy milk" in text


async def test_google_sections_skipped_when_not_connected(ctx: SkillContext, http_handler) -> None:
    http_handler["fn"] = google_handler
    text = await build_briefing(ctx, monitor=None)
    assert "Weather" in text and "Calendar" not in text and "Tasks" not in text


async def test_sent_once_per_day_in_window(
    ctx: SkillContext, http_handler, clock: FakeClock
) -> None:
    http_handler["fn"] = google_handler
    sent: list[str] = []

    async def notify(user_id: int, text: str) -> None:
        sent.append(text)

    scheduler = BriefingScheduler(ctx, None, notify, Time(7, 0))
    clock.current = clock.current.replace(hour=11, minute=59)  # 06:59 EST
    assert await scheduler.run_once() is False
    clock.advance(minutes=1)  # 07:00
    assert await scheduler.run_once() is True
    assert await scheduler.run_once() is False  # once per day
    clock.advance(hours=24)  # next day 07:00
    assert await scheduler.run_once() is True
    assert len(sent) == 2


async def test_catches_up_but_not_in_the_evening(
    ctx: SkillContext, http_handler, clock: FakeClock
) -> None:
    http_handler["fn"] = google_handler

    async def notify(user_id: int, text: str) -> None:
        pass

    scheduler = BriefingScheduler(ctx, None, notify, Time(7, 0))
    # The frozen clock is 14:30, more than 5 h after 07:00: too late for a "morning" briefing.
    assert await scheduler.run_once() is False
    clock.current = clock.current.replace(hour=14, minute=0)  # 09:00 EST: JARVIS was down at 7
    assert await scheduler.run_once() is True
