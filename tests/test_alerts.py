from datetime import timedelta

from jarvis.alerts import AlertManager
from jarvis.memory import Database
from tests.conftest import OWNER, FakeClock


class Outbox:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.fail = False

    async def __call__(self, user_id: int, text: str) -> None:
        assert user_id == OWNER
        if self.fail:
            raise ConnectionError("discord down")
        self.sent.append(text)


def make(db: Database, clock: FakeClock) -> tuple[AlertManager, Outbox]:
    outbox = Outbox()
    return AlertManager(db, clock, outbox, OWNER), outbox


async def test_unmuted_alert_is_sent_immediately(db: Database, clock: FakeClock) -> None:
    alerts, outbox = make(db, clock)
    await alerts.send("Internet down")
    assert outbox.sent == ["Internet down"]
    assert await db.undelivered_alerts() == []


async def test_muted_alerts_are_held_then_sent_as_one_digest(
    db: Database, clock: FakeClock
) -> None:
    alerts, outbox = make(db, clock)
    await alerts.mute(clock.now() + timedelta(hours=1))
    await alerts.send("Internet down")
    clock.advance(minutes=10)
    await alerts.send("Internet back")
    assert outbox.sent == []
    assert await alerts.flush() == 0  # still muted

    clock.advance(hours=1)  # mute expires
    assert await alerts.muted_until() is None
    assert await alerts.flush() == 2
    (digest,) = outbox.sent
    assert "Alerts you missed" in digest
    assert "2:30 PM: Internet down" in digest and "2:40 PM: Internet back" in digest
    assert await alerts.flush() == 0  # not sent twice


async def test_unmute_delivers_held_alerts_now(db: Database, clock: FakeClock) -> None:
    alerts, outbox = make(db, clock)
    await alerts.mute(clock.now() + timedelta(hours=8))
    await alerts.send("Disk low")
    await alerts.unmute()
    assert len(outbox.sent) == 1 and "Disk low" in outbox.sent[0]


async def test_failed_delivery_is_retried_by_flush(db: Database, clock: FakeClock) -> None:
    alerts, outbox = make(db, clock)
    outbox.fail = True
    await alerts.send("Router down")
    outbox.fail = False
    assert await alerts.flush() == 1
    assert "Router down" in outbox.sent[0]


async def test_mute_survives_restart(db: Database, clock: FakeClock) -> None:
    first, _ = make(db, clock)
    await first.mute(clock.now() + timedelta(hours=2))
    second, _ = make(db, clock)  # new instance, same database
    assert await second.muted_until() is not None
