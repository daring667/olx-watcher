"""SQLite для аналитики: WAL, busy_timeout и единая схема этапа 1.

Сборщик пишет, панель и мини-апп читают одновременно, поэтому:
* `journal_mode=WAL` — читатели не блокируют писателя;
* `busy_timeout` — вместо мгновенной ошибки «database is locked» ждём;
* читатели открывают базу через `connect(read_only=True)`.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS rate_budget (
    name          TEXT PRIMARY KEY,
    tokens        REAL NOT NULL,
    updated_at    REAL NOT NULL,
    rate_per_min  REAL NOT NULL,
    burst         REAL NOT NULL,
    factor        REAL NOT NULL DEFAULT 1.0,
    paused_until  REAL NOT NULL DEFAULT 0.0
);

CREATE TABLE IF NOT EXISTS request_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    service     TEXT NOT NULL,
    kind        TEXT NOT NULL,
    status      INTEGER,
    latency_ms  INTEGER,
    ok          INTEGER NOT NULL,
    note        TEXT
);

CREATE INDEX IF NOT EXISTS request_log_ts ON request_log(ts);
CREATE INDEX IF NOT EXISTS request_log_kind_ts ON request_log(kind, ts);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def connect(path: str | Path, read_only: bool = False) -> sqlite3.Connection:
    """Открывает базу с нужными pragma. Схему создаёт только writer."""
    db_path = Path(path)
    if read_only:
        connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
        connection.execute("PRAGMA query_only=ON")
    else:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(db_path, timeout=10)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("PRAGMA busy_timeout=5000")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA temp_store=MEMORY")
    connection.row_factory = sqlite3.Row
    return connection


def init(path: str | Path) -> None:
    """Создаёт таблицы этапа 1. Идемпотентно."""
    with connect(path) as connection:
        connection.executescript(SCHEMA)


def get_meta(connection: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = connection.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(connection: sqlite3.Connection, key: str, value: str) -> None:
    connection.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
