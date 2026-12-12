"""SQLite-backed conversation history and long-term facts."""

from __future__ import annotations

import sqlite3
import threading
import time
from typing import Any

from .config import DATA_DIR

_DB_PATH = DATA_DIR / "jarvis.db"
_lock = threading.Lock()
# WAL + synchronous=NORMAL: commits stop fsyncing the whole journal on every
# chat message (was 180-310ms per insert on this disk, freezing the event
# loop); they now land in ~1ms and durability survives power loss at
# checkpoint time, which is fine for conversation history.
_conn = sqlite3.connect(_DB_PATH, check_same_thread=False)
_conn.row_factory = sqlite3.Row
_conn.execute("PRAGMA journal_mode=WAL")
_conn.execute("PRAGMA synchronous=NORMAL")
_conn.execute("PRAGMA busy_timeout=5000")

_conn.executescript(
    """
    CREATE TABLE IF NOT EXISTS messages (
        id      INTEGER PRIMARY KEY AUTOINCREMENT,
        session TEXT NOT NULL,
        role    TEXT NOT NULL,
        content TEXT NOT NULL,
        ts      REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session, id);

    CREATE TABLE IF NOT EXISTS facts (
        key     TEXT PRIMARY KEY,
        value   TEXT NOT NULL,
        ts      REAL NOT NULL
    );
    """
)
_conn.commit()


# --- Conversation history --------------------------------------------------

def add_message(session: str, role: str, content: str) -> None:
    with _lock:
        _conn.execute(
            "INSERT INTO messages(session, role, content, ts) VALUES (?,?,?,?)",
            (session, role, content, time.time()),
        )
        _conn.commit()


def recent_messages(session: str, limit: int) -> list[dict[str, str]]:
    with _lock:
        rows = _conn.execute(
            "SELECT role, content FROM messages WHERE session=? ORDER BY id DESC LIMIT ?",
            (session, limit),
        ).fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


def list_messages(session: str, limit: int = 200) -> list[dict[str, Any]]:
    """Full transcript for the UI (oldest → newest)."""
    with _lock:
        rows = _conn.execute(
            "SELECT role, content, ts FROM messages WHERE session=? "
            "ORDER BY id DESC LIMIT ?",
            (session, max(1, min(limit, 500))),
        ).fetchall()
    return [
        {"role": r["role"], "content": r["content"], "ts": r["ts"]}
        for r in reversed(rows)
    ]


def clear_session(session: str) -> None:
    with _lock:
        _conn.execute("DELETE FROM messages WHERE session=?", (session,))
        _conn.commit()


# --- Long-term facts -------------------------------------------------------

def set_fact(key: str, value: str) -> None:
    with _lock:
        _conn.execute(
            "INSERT INTO facts(key, value, ts) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, ts=excluded.ts",
            (key, value, time.time()),
        )
        _conn.commit()


def get_fact(key: str) -> str | None:
    with _lock:
        row = _conn.execute("SELECT value FROM facts WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def list_facts(limit: int = 100) -> list[dict[str, Any]]:
    with _lock:
        rows = _conn.execute(
            "SELECT key, value FROM facts ORDER BY ts DESC LIMIT ?", (limit,)
        ).fetchall()
    return [{"key": r["key"], "value": r["value"]} for r in rows]


def delete_fact(key: str) -> bool:
    with _lock:
        cur = _conn.execute("DELETE FROM facts WHERE key=?", (key,))
        _conn.commit()
    return cur.rowcount > 0
