from datetime import date

import pytest
from pydantic import ValidationError

from jarvis.skills import SkillContext
from jarvis.skills.builtin.reminders import (
    CancelReminder,
    CancelReminderParams,
    ListReminders,
    SetReminder,
    SetReminderParams,
)
from tests.conftest import OWNER

# The frozen clock says it's Wed 2026-12-02 14:30 EST.


async def test_time_today_is_interpreted_as_local(ctx: SkillContext) -> None:
    result = await SetReminder(ctx).run(SetReminderParams(text="call mom", time="18:00"))
    assert result == "Reminder #1 set for Wed Dec 02 6:00 PM: call mom"
    (r,) = await ctx.db.pending_reminders(OWNER)
    assert r.due_at.isoformat() == "2026-12-02T23:00:00+00:00"  # 6pm EST == 23:00 UTC


async def test_time_already_passed_today_means_tomorrow(ctx: SkillContext) -> None:
    result = await SetReminder(ctx).run(SetReminderParams(text="gym", time="09:00"))
    assert "Thu Dec 03 9:00 AM" in result


async def test_explicit_date(ctx: SkillContext) -> None:
    params = SetReminderParams(text="rent", time="9:00", date=date(2026, 12, 5))
    assert "Sat Dec 05 9:00 AM" in await SetReminder(ctx).run(params)


async def test_explicit_past_date_is_rejected(ctx: SkillContext) -> None:
    params = SetReminderParams(text="too late", time="09:00", date=date(2026, 12, 2))
    result = await SetReminder(ctx).run(params)
    assert result.startswith("Error:") and "in the past" in result
    assert await ctx.db.pending_reminders(OWNER) == []


async def test_relative_time(ctx: SkillContext) -> None:
    result = await SetReminder(ctx).run(SetReminderParams(text="pizza", in_minutes=20))
    assert "2:50 PM" in result


@pytest.mark.parametrize(
    "kwargs",
    [
        {},  # no time at all
        {"time": "18:00", "in_minutes": 5},  # both
        {"date": date(2026, 12, 3), "in_minutes": 5},  # date without time
        {"time": "T18:00:00"},  # what the model sent before the redesign
        {"time": "25:00"},
        {"time": "13pm"},
        {"time": "noonish"},
    ],
)
def test_invalid_params_are_rejected(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        SetReminderParams(text="x", **kwargs)


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("9am", "09:00"),
        ("6pm", "18:00"),
        ("7:15 pm", "19:15"),
        ("12am", "00:00"),
        ("12pm", "12:00"),
        ("6 P.M.", "18:00"),
        ("18:00:00", "18:00"),
        ("18:00", "18:00"),
    ],
)
def test_common_time_formats_are_normalized(given: str, expected: str) -> None:
    assert SetReminderParams(text="x", time=given).time == expected


async def test_list_and_cancel(ctx: SkillContext) -> None:
    await SetReminder(ctx).run(SetReminderParams(text="later", in_minutes=120))
    await SetReminder(ctx).run(SetReminderParams(text="sooner", in_minutes=10))
    listing = await ListReminders(ctx).run(ListReminders.Params())
    assert listing.index("sooner") < listing.index("later")  # soonest first

    assert await CancelReminder(ctx).run(CancelReminderParams(reminder_id=1)) == (
        "Cancelled reminder #1."
    )
    assert "later" not in await ListReminders(ctx).run(ListReminders.Params())
    result = await CancelReminder(ctx).run(CancelReminderParams(reminder_id=1))
    assert result.startswith("Error")  # can't cancel twice
