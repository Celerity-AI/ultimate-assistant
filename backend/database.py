"""SQLite database — schema init and CRUD for chats, messages, schedules."""

import logging
import aiosqlite
import uuid
from pathlib import Path
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

DB_PATH = Path(__file__).parent / "data" / "ua.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
    id TEXT PRIMARY KEY,
    context_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT 'New Chat',
    session_id TEXT,
    model TEXT,
    thinking_effort TEXT,
    total_cost_usd REAL NOT NULL DEFAULT 0,
    last_turn_stats TEXT,
    source TEXT NOT NULL DEFAULT 'pwa',
    provider TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    tool_name TEXT,
    tool_input TEXT,
    thinking TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS schedules (
    id TEXT PRIMARY KEY,
    context_id TEXT NOT NULL,
    name TEXT NOT NULL,
    cron TEXT NOT NULL,
    task TEXT NOT NULL,
    enabled INTEGER DEFAULT 1,
    last_run TEXT,
    notify_matrix_room TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS schedule_runs (
    id TEXT PRIMARY KEY,
    schedule_id TEXT NOT NULL,
    started_at TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at TEXT,
    status TEXT NOT NULL,
    summary TEXT,
    error TEXT,
    FOREIGN KEY (schedule_id) REFERENCES schedules(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_schedule_runs_schedule_id ON schedule_runs(schedule_id);

CREATE TABLE IF NOT EXISTS telegram_sessions (
    telegram_chat_id   INTEGER NOT NULL,
    telegram_topic_id  INTEGER,
    ua_chat_id         TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    context_id         TEXT NOT NULL,
    last_activity_at   TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (telegram_chat_id, telegram_topic_id)
);

CREATE INDEX IF NOT EXISTS idx_telegram_sessions_ua_chat ON telegram_sessions(ua_chat_id);
"""


async def init_db():
    """Create tables if they don't exist. Idempotently add new columns."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(SCHEMA)
        await db.execute("PRAGMA journal_mode=WAL")

        # schedules: notify_matrix_room (existing)
        cursor = await db.execute("PRAGMA table_info(schedules)")
        cols = [row[1] for row in await cursor.fetchall()]
        if "notify_matrix_room" not in cols:
            await db.execute("ALTER TABLE schedules ADD COLUMN notify_matrix_room TEXT")

        # chats: new columns (D)
        cursor = await db.execute("PRAGMA table_info(chats)")
        chat_cols = [row[1] for row in await cursor.fetchall()]
        if "model" not in chat_cols:
            await db.execute("ALTER TABLE chats ADD COLUMN model TEXT")
        if "thinking_effort" not in chat_cols:
            await db.execute("ALTER TABLE chats ADD COLUMN thinking_effort TEXT")
        if "total_cost_usd" not in chat_cols:
            await db.execute("ALTER TABLE chats ADD COLUMN total_cost_usd REAL NOT NULL DEFAULT 0")
        if "last_turn_stats" not in chat_cols:
            await db.execute("ALTER TABLE chats ADD COLUMN last_turn_stats TEXT")
        if "source" not in chat_cols:
            await db.execute("ALTER TABLE chats ADD COLUMN source TEXT NOT NULL DEFAULT 'pwa'")
        if "provider" not in chat_cols:
            await db.execute("ALTER TABLE chats ADD COLUMN provider TEXT")
            logger.info("Added 'provider' column to chats table")

        # messages: new columns (D)
        cursor = await db.execute("PRAGMA table_info(messages)")
        msg_cols = [row[1] for row in await cursor.fetchall()]
        if "thinking" not in msg_cols:
            await db.execute("ALTER TABLE messages ADD COLUMN thinking TEXT")

        await db.commit()


async def get_db() -> aiosqlite.Connection:
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA foreign_keys = ON")
    return db


# ── Chats ──

async def create_chat(context_id: str, title: str = "New Chat", source: str = "pwa", model: str | None = None) -> dict:
    chat_id = str(uuid.uuid4())
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute(
            "INSERT INTO chats (id, context_id, title, source, model) VALUES (?, ?, ?, ?, ?)",
            (chat_id, context_id, title, source, model),
        )
        await db.commit()
        cursor = await db.execute("SELECT * FROM chats WHERE id = ?", (chat_id,))
        row = await cursor.fetchone()
        return dict(row)


async def list_chats(context_id: str, limit: int = 50, offset: int = 0) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM chats WHERE context_id = ? ORDER BY updated_at DESC LIMIT ? OFFSET ?",
            (context_id, limit, offset),
        )
        return [dict(row) for row in await cursor.fetchall()]


async def get_chat(chat_id: str) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM chats WHERE id = ?", (chat_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None


async def update_chat(chat_id: str, **kwargs) -> None:
    """Update a chat row.

    Standard columns are set via kwargs by name. The special kwarg
    `total_cost_usd_delta` performs an atomic `+=` so concurrent turns
    accumulate correctly.
    """
    allowed = {
        "title", "session_id", "updated_at",
        "model", "thinking_effort", "last_turn_stats",
        "provider",
    }
    delta = kwargs.pop("total_cost_usd_delta", None)
    fields = {k: v for k, v in kwargs.items() if k in allowed}

    if not fields and delta is None:
        return

    async with aiosqlite.connect(DB_PATH) as db:
        if fields:
            set_clause = ", ".join(f"{k} = ?" for k in fields)
            values = list(fields.values()) + [chat_id]
            await db.execute(f"UPDATE chats SET {set_clause} WHERE id = ?", values)
        if delta is not None:
            await db.execute(
                "UPDATE chats SET total_cost_usd = total_cost_usd + ? WHERE id = ?",
                (float(delta), chat_id),
            )
        await db.commit()


async def delete_chat(chat_id: str) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("DELETE FROM chats WHERE id = ?", (chat_id,))
        await db.commit()
        return cursor.rowcount > 0


# ── Messages ──

async def add_message(chat_id: str, role: str, content: str,
                      tool_name: str | None = None, tool_input: str | None = None,
                      thinking: str | None = None) -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "INSERT INTO messages (chat_id, role, content, tool_name, tool_input, thinking) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (chat_id, role, content, tool_name, tool_input, thinking),
        )
        msg_id = cursor.lastrowid
        # Touch chat updated_at
        await db.execute(
            "UPDATE chats SET updated_at = datetime('now') WHERE id = ?", (chat_id,)
        )
        await db.commit()
        cursor = await db.execute("SELECT * FROM messages WHERE id = ?", (msg_id,))
        row = await cursor.fetchone()
        return dict(row)


async def list_messages(chat_id: str, limit: int = 200, offset: int = 0) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM messages WHERE chat_id = ? ORDER BY created_at ASC LIMIT ? OFFSET ?",
            (chat_id, limit, offset),
        )
        return [dict(row) for row in await cursor.fetchall()]


# ── Schedules ──

async def get_schedule(schedule_id: str) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None


async def create_schedule(context_id: str, name: str, cron: str, task: str,
                          notify_matrix_room: str | None = None) -> dict:
    schedule_id = str(uuid.uuid4())
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute(
            "INSERT INTO schedules (id, context_id, name, cron, task, notify_matrix_room) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (schedule_id, context_id, name, cron, task, notify_matrix_room),
        )
        await db.commit()
        cursor = await db.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,))
        row = await cursor.fetchone()
        return dict(row)


async def list_schedules(context_id: str) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM schedules WHERE context_id = ? ORDER BY created_at DESC", (context_id,)
        )
        return [dict(row) for row in await cursor.fetchall()]


async def update_schedule(schedule_id: str, **kwargs) -> dict | None:
    allowed = {"name", "cron", "task", "enabled", "last_run", "notify_matrix_room"}
    fields = {k: v for k, v in kwargs.items() if k in allowed}
    if not fields:
        return None
    set_clause = ", ".join(f"{k} = ?" for k in fields)
    values = list(fields.values()) + [schedule_id]
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute(f"UPDATE schedules SET {set_clause} WHERE id = ?", values)
        await db.commit()
        cursor = await db.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None


async def delete_schedule(schedule_id: str) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
        await db.commit()
        return cursor.rowcount > 0


# ── Schedule Runs ──

async def create_schedule_run(schedule_id: str) -> dict:
    run_id = str(uuid.uuid4())
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute(
            "INSERT INTO schedule_runs (id, schedule_id, status) VALUES (?, ?, 'running')",
            (run_id, schedule_id),
        )
        await db.commit()
        cursor = await db.execute("SELECT * FROM schedule_runs WHERE id = ?", (run_id,))
        row = await cursor.fetchone()
        return dict(row)


async def finish_schedule_run(run_id: str, status: str, summary: str | None = None,
                              error: str | None = None) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE schedule_runs SET status = ?, summary = ?, error = ?, "
            "finished_at = datetime('now') WHERE id = ?",
            (status, summary, error, run_id),
        )
        await db.commit()


async def list_schedule_runs(schedule_id: str, limit: int = 20) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM schedule_runs WHERE schedule_id = ? "
            "ORDER BY started_at DESC LIMIT ?",
            (schedule_id, limit),
        )
        return [dict(row) for row in await cursor.fetchall()]


# ── Telegram Sessions ──

async def get_telegram_session(chat_id: int, topic_id: int | None) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM telegram_sessions WHERE telegram_chat_id=? "
            "AND (telegram_topic_id IS ? OR telegram_topic_id=?)",
            (chat_id, topic_id, topic_id),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None


async def upsert_telegram_session(
    chat_id: int, topic_id: int | None, ua_chat_id: str, context_id: str
) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        if topic_id is None:
            # NULL != NULL in SQLite unique constraints, so UPSERT won't match.
            # DELETE + INSERT ensures idempotency for DM sessions.
            await db.execute(
                "DELETE FROM telegram_sessions WHERE telegram_chat_id=? AND telegram_topic_id IS NULL",
                (chat_id,),
            )
            await db.execute(
                "INSERT INTO telegram_sessions(telegram_chat_id, telegram_topic_id, ua_chat_id, context_id) "
                "VALUES (?, NULL, ?, ?)",
                (chat_id, ua_chat_id, context_id),
            )
        else:
            await db.execute(
                "INSERT INTO telegram_sessions(telegram_chat_id, telegram_topic_id, ua_chat_id, context_id) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(telegram_chat_id, telegram_topic_id) DO UPDATE SET "
                "ua_chat_id=excluded.ua_chat_id, context_id=excluded.context_id, "
                "last_activity_at=datetime('now')",
                (chat_id, topic_id, ua_chat_id, context_id),
            )
        await db.commit()


async def touch_telegram_session(chat_id: int, topic_id: int | None) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE telegram_sessions SET last_activity_at=datetime('now') "
            "WHERE telegram_chat_id=? AND (telegram_topic_id IS ? OR telegram_topic_id=?)",
            (chat_id, topic_id, topic_id),
        )
        await db.commit()


async def delete_telegram_session(chat_id: int, topic_id: int | None) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "DELETE FROM telegram_sessions WHERE telegram_chat_id=? "
            "AND (telegram_topic_id IS ? OR telegram_topic_id=?)",
            (chat_id, topic_id, topic_id),
        )
        await db.commit()


async def list_recent_chats(context_id: str | None = None, limit: int = 10) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        if context_id:
            cursor = await db.execute(
                "SELECT * FROM chats WHERE context_id=? ORDER BY updated_at DESC LIMIT ?",
                (context_id, limit),
            )
        else:
            cursor = await db.execute(
                "SELECT * FROM chats ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            )
        return [dict(r) for r in await cursor.fetchall()]
