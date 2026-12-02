"""Google Calendar: see what's coming up, and add events.

Deleting and moving events are deliberately not offered yet. They should go through a
confirmation step that the model can't skip, which will be built separately. Until then
the user does those in the Google Calendar app.
"""

from datetime import date as Date
from datetime import datetime, timedelta
from datetime import time as Time
from typing import Any

from pydantic import BaseModel, Field, field_validator

from jarvis.clock import Clock
from jarvis.google import CALENDAR_API_URL
from jarvis.skills.common import TIME_PATTERN, normalize_time
from jarvis.skills.google_skill import GoogleSkill


class ListEventsParams(BaseModel):
    start_date: Date | None = Field(
        default=None, description="First day to show, YYYY-MM-DD. Omit for today."
    )
    days: int = Field(default=1, ge=1, le=14, description="How many days to show.")


class ListEvents(GoogleSkill):
    name = "list_calendar_events"
    description = (
        "List events on the user's Google Calendar for a day or range of days. "
        "Use for 'what's on today/tomorrow/this week', 'am I free Friday?'."
    )
    Params = ListEventsParams

    async def run(self, params: ListEventsParams) -> str:
        clock = self.ctx.clock
        start_day = params.start_date or clock.now().date()
        start = clock.localize(datetime.combine(start_day, Time()))
        end = start + timedelta(days=params.days)
        data = await self.google.request(
            "GET",
            f"{CALENDAR_API_URL}/calendars/{self.ctx.settings.google_calendar_id}/events",
            params={
                "timeMin": start.isoformat(),
                "timeMax": end.isoformat(),
                "singleEvents": "true",  # expand recurring events into occurrences
                "orderBy": "startTime",
                "maxResults": 100,
            },
        )
        events = data.get("items", [])
        span = start_day.strftime("%a %b %d")
        if params.days > 1:
            span += f" to {(start_day + timedelta(days=params.days - 1)).strftime('%a %b %d')}"
        if not events:
            return f"No events {span}."
        return f"Events {span}:\n" + "\n".join(format_event(e, clock) for e in events)


def format_event(event: dict[str, Any], clock: Clock) -> str:
    title = event.get("summary") or "(no title)"
    start, end = event.get("start", {}), event.get("end", {})
    if "dateTime" in start:
        s = clock.localize(datetime.fromisoformat(start["dateTime"]))
        e = clock.localize(datetime.fromisoformat(end["dateTime"]))
        when = f"{s:%a %b %d} {_clock_time(s)}–{_clock_time(e)}"
    else:
        when = f"{Date.fromisoformat(start['date']):%a %b %d} (all day)"
    where = f" @ {event['location']}" if event.get("location") else ""
    return f"- {when}: {title}{where}"


def _clock_time(dt: datetime) -> str:
    return dt.strftime("%I:%M %p").lstrip("0")


class AddEventParams(BaseModel):
    title: str = Field(min_length=1, description="Event title, e.g. 'Dentist'.")
    date: Date | None = Field(
        default=None,
        description="YYYY-MM-DD if the user named a day ('tomorrow', 'Friday'). Omit for today.",
    )
    time: str | None = Field(
        default=None,
        pattern=TIME_PATTERN,
        description="24-hour start time as the user said it, e.g. '3pm' -> '15:00'. "
        "Omit for an all-day event.",
    )
    duration_minutes: int = Field(
        default=60, ge=5, le=24 * 60, description="Length in minutes; default 60."
    )
    location: str | None = Field(default=None, description="Where, if the user said.")

    _normalize_time = field_validator("time", mode="before")(normalize_time)


class AddEvent(GoogleSkill):
    name = "add_calendar_event"
    description = (
        "Add an event to the user's Google Calendar (it syncs to their phone). "
        "Use for appointments and plans: 'add dentist Thursday 3pm', 'put lunch with Sam "
        "on my calendar'. For 'remind me' requests use set_reminder instead."
    )
    Params = AddEventParams

    async def run(self, params: AddEventParams) -> str:
        clock = self.ctx.clock
        day = params.date or clock.now().date()
        body: dict[str, Any] = {"summary": params.title}
        if params.location:
            body["location"] = params.location
        tz = clock.tz.key
        if params.time is None:
            # All-day events use dates, and the end date is exclusive.
            body["start"] = {"date": day.isoformat()}
            body["end"] = {"date": (day + timedelta(days=1)).isoformat()}
        else:
            hour, minute = map(int, params.time.split(":"))
            start = datetime.combine(day, Time(hour, minute))
            end = start + timedelta(minutes=params.duration_minutes)
            body["start"] = {"dateTime": start.isoformat(), "timeZone": tz}
            body["end"] = {"dateTime": end.isoformat(), "timeZone": tz}

        created = await self.google.request(
            "POST",
            f"{CALENDAR_API_URL}/calendars/{self.ctx.settings.google_calendar_id}/events",
            json=body,
        )
        return "Added to Google Calendar: " + format_event(created, clock).removeprefix("- ")
