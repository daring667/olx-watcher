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

-- Этап 2: сырые карточки и история. Схема намеренно широкая: всё, что
-- понадобится классификатору и агрегатам, уже лежит в raw_json.
CREATE TABLE IF NOT EXISTS ads (
    ad_id           TEXT PRIMARY KEY,
    url             TEXT,
    title           TEXT,
    description     TEXT,
    subcategory     TEXT,
    category_id     INTEGER,
    price           INTEGER,
    currency        TEXT,
    price_kind      TEXT,
    region          TEXT,
    city            TEXT,
    district        TEXT,
    seller_id       TEXT,
    seller_name     TEXT,
    business        INTEGER,
    created_at      TEXT,
    last_refresh_at TEXT,
    valid_to        TEXT,
    status          TEXT,
    first_seen      REAL NOT NULL,
    last_seen       REAL NOT NULL,
    raw_json        TEXT
);

CREATE TABLE IF NOT EXISTS ad_snapshots (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ad_id      TEXT NOT NULL,
    ts         REAL NOT NULL,
    price      INTEGER,
    currency   TEXT,
    price_kind TEXT,
    status     TEXT,
    note       TEXT
);

CREATE INDEX IF NOT EXISTS ad_snapshots_ad_ts ON ad_snapshots(ad_id, ts);

-- Просмотры — отдельная история: снимаются раз в 6–12 часов, а не с каждой
-- сменой цены. Так цена и просмотры не засоряют друг друга.
CREATE TABLE IF NOT EXISTS view_snapshots (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ad_id      TEXT NOT NULL,
    ts         REAL NOT NULL,
    views      INTEGER,
    views_delta INTEGER
);

CREATE INDEX IF NOT EXISTS view_snapshots_ad_ts ON view_snapshots(ad_id, ts);

-- Этап 3: очередь админа и метки. Одна открытая карточка на объявление;
-- после решения появляется метка, а карточка закрывается.
CREATE TABLE IF NOT EXISTS review_queue (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ad_id       TEXT NOT NULL,
    source      TEXT NOT NULL,              -- disputed | audit
    reason      TEXT NOT NULL,
    priority    INTEGER NOT NULL DEFAULT 0,
    is_audit    INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'open',  -- open | done | skipped
    created_at  REAL NOT NULL,
    resolved_at REAL
);

CREATE UNIQUE INDEX IF NOT EXISTS review_queue_open_ad
    ON review_queue(ad_id) WHERE status = 'open';
CREATE INDEX IF NOT EXISTS review_queue_status ON review_queue(status, priority, created_at);

CREATE TABLE IF NOT EXISTS labels (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    ad_id              TEXT NOT NULL,
    decision           TEXT NOT NULL,        -- accepted | rejected
    group_key          TEXT,
    tags               TEXT,                 -- JSON-массив причин
    comment            TEXT,
    features_json      TEXT,                 -- признаки на момент решения
    source             TEXT NOT NULL,        -- disputed | audit | manual
    classifier_version TEXT,
    rules_version      TEXT,
    threshold_version  TEXT,
    created_at         REAL NOT NULL,
    created_by         TEXT
);

CREATE INDEX IF NOT EXISTS labels_ad ON labels(ad_id, created_at);
CREATE INDEX IF NOT EXISTS labels_source ON labels(source, created_at);

-- Этап 4: постоянные дневные агрегаты рынка (Live). По ним мгновенно строятся
-- графики за день / неделю / месяц / год / всё время без чтения архива.
CREATE TABLE IF NOT EXISTS market_daily (
    day          TEXT NOT NULL,              -- YYYY-MM-DD (Asia/Almaty)
    group_key    TEXT NOT NULL,              -- точная группа или 'cat:<категория>'
    region       TEXT NOT NULL DEFAULT '',   -- '' = весь Казахстан
    active_n     INTEGER NOT NULL DEFAULT 0,
    new_n        INTEGER NOT NULL DEFAULT 0,
    closed_n     INTEGER NOT NULL DEFAULT 0,
    sold_proxy_n INTEGER NOT NULL DEFAULT 0,
    expired_n    INTEGER NOT NULL DEFAULT 0,
    deleted_n    INTEGER NOT NULL DEFAULT 0,
    median_price INTEGER,
    p25_price    INTEGER,
    p75_price    INTEGER,
    mean_price   INTEGER,
    views_total  INTEGER,
    views_delta  INTEGER,
    outliers_n   INTEGER NOT NULL DEFAULT 0,
    excluded_n   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(day, group_key, region)
);

CREATE INDEX IF NOT EXISTS market_daily_group_day ON market_daily(group_key, day);

-- Лёгкий индекс перенесённых в архив объявлений: по нему сборщик не скачивает
-- архивные карточки повторно, если они снова встретятся в выдаче.
CREATE TABLE IF NOT EXISTS archived_ids (
    ad_id       TEXT PRIMARY KEY,
    archived_at REAL NOT NULL
);

-- Этап 5: ручные разрешения на аналитику поверх подписки бота.
-- Основной источник прав — watcher.sqlite3 (users.paid_until, триал и платные),
-- эта таблица нужна для ручной выдачи/отзыва без изменения подписки.
CREATE TABLE IF NOT EXISTS entitlements (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id    TEXT NOT NULL,
    feature    TEXT NOT NULL DEFAULT 'analytics',
    source     TEXT NOT NULL,                -- subscription | manual | trial | owner
    expires_at REAL,
    revoked_at REAL,
    created_at REAL NOT NULL,
    created_by TEXT
);

CREATE INDEX IF NOT EXISTS entitlements_chat ON entitlements(chat_id, feature, expires_at);

-- Этап 6 (техдолг): журнал суточной инвентаризации по региональным срезам.
CREATE TABLE IF NOT EXISTS crawl_slices (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    category_id    TEXT NOT NULL,
    slice_url      TEXT NOT NULL,
    estimated_total INTEGER,
    seen_n         INTEGER NOT NULL DEFAULT 0,
    complete       INTEGER NOT NULL DEFAULT 0,
    created_at     REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS crawl_runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    category_id  TEXT NOT NULL,
    started_at   REAL NOT NULL,
    finished_at  REAL,
    seen_n       INTEGER NOT NULL DEFAULT 0,
    new_n        INTEGER NOT NULL DEFAULT 0,
    gone_n       INTEGER NOT NULL DEFAULT 0,
    complete     INTEGER NOT NULL DEFAULT 0,
    note         TEXT
);
"""

# Колонки, добавленные после первого запуска. SQLite не умеет
# `ADD COLUMN IF NOT EXISTS`, поэтому проверяем PRAGMA table_info.
ADDED_COLUMNS = {
    "ads": {
        "group_key": "TEXT",
        "group_name": "TEXT",
        "intent": "TEXT",
        "decision": "TEXT",
        "decision_reason": "TEXT",
        "stats_override": "INTEGER",
        "model_group": "TEXT",
        "model_confidence": "REAL",
        "model_at": "REAL",
        "confidence_raw": "REAL",
        "confidence_calibrated": "REAL",
        "classifier_version": "TEXT",
        "rules_version": "TEXT",
        "threshold_version": "TEXT",
        "attributes_json": "TEXT",
        "classified_at": "REAL",
        "last_detail_at": "REAL",
        "price_outlier": "INTEGER NOT NULL DEFAULT 0",
        "price_z": "REAL",
        "in_stats": "INTEGER NOT NULL DEFAULT 1",
        "exit_kind": "TEXT",
        "closed_at": "REAL",
        "life_id": "TEXT",
        "relist_count": "INTEGER NOT NULL DEFAULT 0",
        "days_on_market": "REAL",
        "sale_price_estimate": "INTEGER",
    },
}


def _migrate(connection: sqlite3.Connection) -> None:
    for table, columns in ADDED_COLUMNS.items():
        present = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        for name, definition in columns.items():
            if name not in present:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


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
    """Создаёт таблицы и добавляет недостающие колонки. Идемпотентно."""
    with connect(path) as connection:
        connection.executescript(SCHEMA)
        _migrate(connection)


def get_meta(connection: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = connection.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(connection: sqlite3.Connection, key: str, value: str) -> None:
    connection.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
