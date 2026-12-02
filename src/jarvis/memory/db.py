"""SQLite storage for conversation history (and, in later phases, reminders and notes).

Schema changes are handled with a tiny migration system: SQLite has a built-in integer
`PRAGMA user_version` per database file. Each entry in MIGRATIONS runs once, in order, and
bumps that number — so an existing database on the server upgrades itself on startup.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

from jarvis.llm.base import Role

log = logging.getLogger(__name__)

MIGRATIONS: list[str] = [
    # v1: conversation history
    """
    CREATE TABLE messages (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id    INTEGER NOT NULL,
        role       TEXT    NOT NULL CHECK (role IN ('user', 'assistant')),
        content    TEXT    NOT NULL,
        created_at TEXT    NOT NULL  -- ISO-8601, always UTC
    );
    CREATE INDEX idx_messages_user ON messages (user_id, id);
    """,
    # v2: reminders and notes
    """
    CREATE TABLE reminders (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id    INTEGER NOT NULL,
        text       TEXT    NOT NULL,
        due_at     TEXT    NOT NULL,  -- UTC ISO-8601
        created_at TEXT    NOT NULL,
        sent_at    TEXT,              -- NULL until delivered
        cancelled  INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX idx_reminders_pending ON reminders (sent_at, cancelled, due_at);

    CREATE TABLE notes (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id    INTEGER NOT NULL,
        text       TEXT    NOT NULL,
        created_at TEXT    NOT NULL
    );
    """,
    # v3: alerts (history + queue while muted) and small persistent key/value state
    """
    CREATE TABLE alerts (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        text         TEXT NOT NULL,
        created_at   TEXT NOT NULL,
        delivered_at TEXT            -- NULL while held back by a mute
    );
    CREATE INDEX idx_alerts_undelivered ON alerts (delivered_at);

    CREATE TABLE kv (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    """,
]


@dataclass(frozen=True)
class StoredMessage:
    role: Role
    content: str
    created_at: datetime


class Database:
    def __init__(self, path: Path | str) -> None:
        self._path = str(path)
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        if self._path != ":memory:":
            Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self._path)
        # WAL = fewer, smaller disk writes (kinder to the server's eMMC) and readers
        # don't block the writer.
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA foreign_keys=ON")
        await self._migrate()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database.connect() has not been called")
        return self._conn

    async def _migrate(self) -> None:
        async with self.conn.execute("PRAGMA user_version") as cur:
            row = await cur.fetchone()
        version = row[0] if row else 0
        for i, script in enumerate(MIGRATIONS[version:], start=version + 1):
            log.info("Applying database migration v%d", i)
            await self.conn.executescript(script)
            await self.conn.execute(f"PRAGMA user_version = {i}")
        await self.conn.commit()

    # --- conversation history ---

    async def add_message(self, user_id: int, role: Role, content: str) -> None:
        await self.conn.execute(
            "INSERT INTO messages (user_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            (user_id, role, content, _utcnow_iso()),
        )
        await self.conn.commit()

    async def recent_messages(self, user_id: int, limit: int) -> list[StoredMessage]:
        """The last `limit` messages for this user, oldest first."""
        if limit <= 0:
            return []
        async with self.conn.execute(
            "SELECT role, content, created_at FROM messages WHERE user_id = ? "
            "ORDER BY id DESC LIMIT ?",
            (user_id, limit),
        ) as cur:
            rows = await cur.fetchall()
        return [
            StoredMessage(role=r[0], content=r[1], created_at=datetime.fromisoformat(r[2]))
            for r in reversed(list(rows))
        ]

    async def clear_history(self, user_id: int) -> int:
        cur = await self.conn.execute("DELETE FROM messages WHERE user_id = ?", (user_id,))
        await self.conn.commit()
        return cur.rowcount

    # --- reminders ---

    async def add_reminder(self, user_id: int, text: str, due_at: datetime) -> int:
        cur = await self.conn.execute(
            "INSERT INTO reminders (user_id, text, due_at, created_at) VALUES (?, ?, ?, ?)",
            (user_id, text, _to_utc_iso(due_at), _utcnow_iso()),
        )
        await self.conn.commit()
        assert cur.lastrowid is not None
        return cur.lastrowid

    async def pending_reminders(self, user_id: int) -> list["Reminder"]:
        """Not yet sent and not cancelled, soonest first."""
        return await self._reminders(
            "WHERE user_id = ? AND sent_at IS NULL AND cancelled = 0 ORDER BY due_at", (user_id,)
        )

    async def due_reminders(self, now: datetime) -> list["Reminder"]:
        """Every user's reminders whose time has come but haven't been sent yet."""
        return await self._reminders(
            "WHERE sent_at IS NULL AND cancelled = 0 AND due_at <= ? ORDER BY due_at",
            (_to_utc_iso(now),),
        )

    async def mark_reminder_sent(self, reminder_id: int, sent_at: datetime) -> None:
        await self.conn.execute(
            "UPDATE reminders SET sent_at = ? WHERE id = ?", (_to_utc_iso(sent_at), reminder_id)
        )
        await self.conn.commit()

    async def cancel_reminder(self, user_id: int, reminder_id: int) -> bool:
        cur = await self.conn.execute(
            "UPDATE reminders SET cancelled = 1 "
            "WHERE id = ? AND user_id = ? AND sent_at IS NULL AND cancelled = 0",
            (reminder_id, user_id),
        )
        await self.conn.commit()
        return cur.rowcount == 1

    async def _reminders(self, where: str, args: tuple[object, ...]) -> list["Reminder"]:
        async with self.conn.execute(
            f"SELECT id, user_id, text, due_at FROM reminders {where}", args
        ) as cur:
            rows = await cur.fetchall()
        return [
            Reminder(id=r[0], user_id=r[1], text=r[2], due_at=datetime.fromisoformat(r[3]))
            for r in rows
        ]

    # --- notes ---

    async def add_note(self, user_id: int, text: str) -> int:
        cur = await self.conn.execute(
            "INSERT INTO notes (user_id, text, created_at) VALUES (?, ?, ?)",
            (user_id, text, _utcnow_iso()),
        )
        await self.conn.commit()
        assert cur.lastrowid is not None
        return cur.lastrowid

    async def list_notes(self, user_id: int) -> list["Note"]:
        async with self.conn.execute(
            "SELECT id, text FROM notes WHERE user_id = ? ORDER BY id", (user_id,)
        ) as cur:
            rows = await cur.fetchall()
        return [Note(id=r[0], text=r[1]) for r in rows]

    async def delete_note(self, user_id: int, note_id: int) -> bool:
        cur = await self.conn.execute(
            "DELETE FROM notes WHERE id = ? AND user_id = ?", (note_id, user_id)
        )
        await self.conn.commit()
        return cur.rowcount == 1

    # --- alerts ---

    async def add_alert(self, text: str, at: datetime, delivered: bool) -> int:
        now = _to_utc_iso(at)
        cur = await self.conn.execute(
            "INSERT INTO alerts (text, created_at, delivered_at) VALUES (?, ?, ?)",
            (text, now, now if delivered else None),
        )
        await self.conn.commit()
        assert cur.lastrowid is not None
        return cur.lastrowid

    async def undelivered_alerts(self) -> list["Alert"]:
        async with self.conn.execute(
            "SELECT id, text, created_at FROM alerts WHERE delivered_at IS NULL ORDER BY id"
        ) as cur:
            rows = await cur.fetchall()
        return [Alert(id=r[0], text=r[1], created_at=datetime.fromisoformat(r[2])) for r in rows]

    async def mark_alerts_delivered(self, ids: list[int], at: datetime) -> None:
        now = _to_utc_iso(at)
        await self.conn.executemany(
            "UPDATE alerts SET delivered_at = ? WHERE id = ?", [(now, i) for i in ids]
        )
        await self.conn.commit()

    # --- key/value state (mute-until time, last briefing date, ...) ---

    async def kv_get(self, key: str) -> str | None:
        async with self.conn.execute("SELECT value FROM kv WHERE key = ?", (key,)) as cur:
            row = await cur.fetchone()
        return row[0] if row else None

    async def kv_set(self, key: str, value: str | None) -> None:
        if value is None:
            await self.conn.execute("DELETE FROM kv WHERE key = ?", (key,))
        else:
            await self.conn.execute(
                "INSERT INTO kv (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
        await self.conn.commit()


@dataclass(frozen=True)
class Alert:
    id: int
    text: str
    created_at: datetime


@dataclass(frozen=True)
class Reminder:
    id: int
    user_id: int
    text: str
    due_at: datetime  # timezone-aware, UTC


@dataclass(frozen=True)
class Note:
    id: int
    text: str


def _to_utc_iso(dt: datetime) -> str:
    """Stored timestamps are always UTC ISO strings, so they also sort correctly as text."""
    if dt.tzinfo is None:
        raise ValueError("Refusing to store a naive datetime; attach a timezone first")
    return dt.astimezone(UTC).isoformat()


def _utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()
