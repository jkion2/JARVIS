from pathlib import Path

from jarvis.memory import Database
from jarvis.memory.db import MIGRATIONS


async def test_recent_messages_are_oldest_first_and_limited(db: Database) -> None:
    for i in range(5):
        await db.add_message(1, "user", f"msg {i}")
    recent = await db.recent_messages(1, limit=3)
    assert [m.content for m in recent] == ["msg 2", "msg 3", "msg 4"]


async def test_history_is_per_user(db: Database) -> None:
    await db.add_message(1, "user", "mine")
    await db.add_message(2, "user", "theirs")
    assert [m.content for m in await db.recent_messages(1, 10)] == ["mine"]


async def test_zero_limit_returns_nothing(db: Database) -> None:
    await db.add_message(1, "user", "hi")
    assert await db.recent_messages(1, 0) == []


async def test_clear_history(db: Database) -> None:
    await db.add_message(1, "user", "a")
    await db.add_message(1, "assistant", "b")
    await db.add_message(2, "user", "c")
    assert await db.clear_history(1) == 2
    assert await db.recent_messages(1, 10) == []
    assert len(await db.recent_messages(2, 10)) == 1


async def test_timestamps_are_utc(db: Database) -> None:
    await db.add_message(1, "user", "hi")
    (msg,) = await db.recent_messages(1, 1)
    assert msg.created_at.utcoffset() is not None
    assert msg.created_at.utcoffset().total_seconds() == 0


async def test_data_survives_reopen_and_migrations_run_once(tmp_path: Path) -> None:
    path = tmp_path / "jarvis.db"
    first = Database(path)
    await first.connect()
    await first.add_message(1, "user", "persisted")
    await first.close()

    second = Database(path)
    await second.connect()  # must not try to re-create tables
    async with second.conn.execute("PRAGMA user_version") as cur:
        assert (await cur.fetchone())[0] == len(MIGRATIONS)
    assert [m.content for m in await second.recent_messages(1, 10)] == ["persisted"]
    await second.close()
