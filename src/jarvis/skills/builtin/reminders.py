"""Reminders: stored in SQLite, delivered as a Discord DM by the scheduler at the due time.

The parameters are shaped for a small local model. Benchmarking showed that asking for one
ISO timestamp went wrong: "6pm" said at 2:30pm became 18:30 (minutes copied from the
current time) or just "T18:00:00" with no date. So the model fills in simple pieces —
`time` ("18:00"), an optional `date`, or `in_minutes` for "in 20 minutes" — and this
code does the date arithmetic.
"""

import re
from datetime import date as Date
from datetime import datetime, timedelta
from datetime import time as Time

from pydantic import BaseModel, Field, field_validator, model_validator

from jarvis.clock import Clock, fmt_local
from jarvis.skills import NoParams, Skill

# Accept times up to this far in the past (model rounding, slow replies) and send them now.
GRACE = timedelta(minutes=2)


class SetReminderParams(BaseModel):
    text: str = Field(min_length=1, description="What to remind the user about.")
    time: str | None = Field(
        default=None,
        pattern=r"^([01]?\d|2[0-3]):[0-5]\d$",
        description="24-hour local time exactly as the user said it, e.g. '6pm' -> '18:00', "
        "'7:15am' -> '07:15'. Use with optional date. Don't use with in_minutes.",
    )
    date: Date | None = Field(
        default=None,
        description="YYYY-MM-DD, only if the user named a day (e.g. 'tomorrow', 'Friday'). "
        "Omit for the next occurrence of that time.",
    )
    in_minutes: int | None = Field(
        default=None,
        ge=1,
        description="For relative requests like 'in 20 minutes' or 'in 2 hours' (=120). "
        "Don't use with time.",
    )

    @field_validator("time", mode="before")
    @classmethod
    def normalize_12h(cls, v: object) -> object:
        """Be lenient about what models send: accept '9am', '7:15 pm', '18:00:00'."""
        if not isinstance(v, str):
            return v
        m = re.fullmatch(r"\s*(\d{1,2})(?::(\d{2}))?(?::00)?\s*([ap])\.?m?\.?\s*", v.lower())
        if m:
            hour, minute, ampm = int(m[1]), int(m[2] or 0), m[3]
            if 1 <= hour <= 12:
                hour = hour % 12 + (12 if ampm == "p" else 0)
                return f"{hour:02d}:{minute:02d}"
        m = re.fullmatch(r"\s*(\d{1,2}):(\d{2}):00\s*", v)
        return f"{int(m[1]):02d}:{m[2]}" if m else v

    @model_validator(mode="after")
    def exactly_one_way(self) -> "SetReminderParams":
        if (self.time is None) == (self.in_minutes is None):
            raise ValueError("Provide exactly one of 'time' or 'in_minutes'")
        if self.date is not None and self.time is None:
            raise ValueError("'date' needs a 'time' as well")
        return self

    def due(self, clock: Clock) -> datetime:
        now = clock.now()
        if self.in_minutes is not None:
            return now + timedelta(minutes=self.in_minutes)
        assert self.time is not None
        hour, minute = map(int, self.time.split(":"))
        day = self.date or now.date()
        due = clock.localize(datetime.combine(day, Time(hour, minute)))
        if self.date is None and due < now - GRACE:
            due += timedelta(days=1)  # "at 9am" said in the afternoon means tomorrow
        return due


class SetReminder(Skill):
    name = "set_reminder"
    description = (
        "Schedule a reminder. JARVIS will message the user at that time. "
        "Use for 'remind me at/in/tomorrow ...'."
    )
    Params = SetReminderParams

    async def run(self, params: SetReminderParams) -> str:
        clock = self.ctx.clock
        now = clock.now()
        due = params.due(clock)
        if due < now - GRACE:
            return (
                f"Error: {fmt_local(due, clock)} is in the past (it is now "
                f"{fmt_local(now, clock)}). Ask the user for a future time."
            )
        reminder_id = await self.ctx.db.add_reminder(self.ctx.owner_id, params.text, due)
        return f"Reminder #{reminder_id} set for {fmt_local(due, clock)}: {params.text}"


class ListReminders(Skill):
    name = "list_reminders"
    description = "List the user's upcoming (not yet sent) reminders."
    Params = NoParams

    async def run(self, params: NoParams) -> str:
        reminders = await self.ctx.db.pending_reminders(self.ctx.owner_id)
        if not reminders:
            return "No upcoming reminders."
        return "\n".join(
            f"#{r.id} {fmt_local(r.due_at, self.ctx.clock)}: {r.text}" for r in reminders
        )


class CancelReminderParams(BaseModel):
    reminder_id: int = Field(description="The reminder's # number from list_reminders.")


class CancelReminder(Skill):
    name = "cancel_reminder"
    description = "Cancel an upcoming reminder by its number. Call list_reminders first if unsure."
    Params = CancelReminderParams

    async def run(self, params: CancelReminderParams) -> str:
        if await self.ctx.db.cancel_reminder(self.ctx.owner_id, params.reminder_id):
            return f"Cancelled reminder #{params.reminder_id}."
        return f"Error: no upcoming reminder #{params.reminder_id}."
