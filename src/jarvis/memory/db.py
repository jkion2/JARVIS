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
            (user_id, role, content, datetime.now(UTC).isoformat()),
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
