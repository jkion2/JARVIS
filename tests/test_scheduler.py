from datetime import timedelta

from jarvis.memory import Database
from jarvis.scheduler import ReminderScheduler
from tests.conftest import OWNER, FakeClock


class Outbox:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[tuple[int, str]] = []
        self.fail = fail

    async def __call__(self, user_id: int, text: str) -> None:
        if self.fail:
            raise ConnectionError("discord down")
        self.sent.append((user_id, text))


async def test_reminder_is_sent_once_when_due(db: Database, clock: FakeClock) -> None:
    await db.add_reminder(OWNER, "stretch", clock.now() + timedelta(minutes=10))
    outbox = Outbox()
    scheduler = ReminderScheduler(db, clock, outbox, poll_seconds=30)

    assert await scheduler.run_once() == 0  # not due yet
    clock.advance(minutes=10)
    assert await scheduler.run_once() == 1
    assert outbox.sent == [(OWNER, "⏰ **Reminder:** stretch")]
    assert await scheduler.run_once() == 0  # never sent twice
    assert await db.pending_reminders(OWNER) == []


async def test_overdue_reminder_is_marked_late(db: Database, clock: FakeClock) -> None:
    await db.add_reminder(OWNER, "take meds", clock.now())
    clock.advance(hours=3)  # e.g. JARVIS was down
    outbox = Outbox()
    await ReminderScheduler(db, clock, outbox, poll_seconds=30).run_once()
    assert "late, was due Wed Dec 02 2:30 PM" in outbox.sent[0][1]


async def test_failed_delivery_is_retried(db: Database, clock: FakeClock) -> None:
    await db.add_reminder(OWNER, "retry me", clock.now())
    outbox = Outbox(fail=True)
    scheduler = ReminderScheduler(db, clock, outbox, poll_seconds=30)
    assert await scheduler.run_once() == 0
    outbox.fail = False
    assert await scheduler.run_once() == 1


async def test_cancelled_reminder_is_not_sent(db: Database, clock: FakeClock) -> None:
    rid = await db.add_reminder(OWNER, "nevermind", clock.now())
    await db.cancel_reminder(OWNER, rid)
    outbox = Outbox()
    await ReminderScheduler(db, clock, outbox, poll_seconds=30).run_once()
    assert outbox.sent == []
