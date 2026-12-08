"""Права доступа к аналитике: подписка бота + ручные entitlements.

Проверка всегда серверная: сначала владелец, затем ручная запись в
`entitlements`, затем действующий доступ в `watcher.sqlite3`
(`users.paid_until`, включая триал; заблокированные не проходят).
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

FEATURE = "analytics"


def has_access(
    chat_id: str | int,
    *,
    watcher_conn: sqlite3.Connection | None = None,
    analytics_conn: sqlite3.Connection | None = None,
    owner_ids: set[str] | frozenset[str] = frozenset(),
    now: float | None = None,
) -> tuple[bool, str]:
    """Возвращает (доступ, источник): owner | manual | subscription | none."""
    cid = str(chat_id)
    stamp = time.time() if now is None else now

    if cid in owner_ids:
        return True, "owner"

    if analytics_conn is not None:
        try:
            row = analytics_conn.execute(
                """
                SELECT source FROM entitlements
                WHERE chat_id = ? AND feature = ?
                  AND revoked_at IS NULL
                  AND (expires_at IS NULL OR expires_at > ?)
                ORDER BY created_at DESC LIMIT 1
                """,
                (cid, FEATURE, stamp),
            ).fetchone()
        except sqlite3.Error:
            row = None
        if row is not None:
            return True, str(row[0] if not isinstance(row, dict) else row["source"])

    if watcher_conn is not None:
        try:
            row = watcher_conn.execute(
                "SELECT paid_until, blocked FROM users WHERE chat_id = ?", (cid,)
            ).fetchone()
        except sqlite3.Error:
            row = None
        if row is not None:
            paid_until = row["paid_until"] if not isinstance(row, dict) else row["paid_until"]
            blocked = row["blocked"] if not isinstance(row, dict) else row["blocked"]
            if paid_until and paid_until > stamp and not blocked:
                return True, "subscription"

    return False, "none"


def grant(
    connection: sqlite3.Connection,
    chat_id: str | int,
    *,
    days: float | None = None,
    source: str = "manual",
    by: str = "admin",
    now: float | None = None,
) -> int:
    """Выдаёт право на аналитику (id новой записи)."""
    stamp = time.time() if now is None else now
    expires = stamp + days * 86400 if days else None
    cursor = connection.execute(
        """
        INSERT INTO entitlements(chat_id, feature, source, expires_at, created_at, created_by)
        VALUES(?, ?, ?, ?, ?, ?)
        """,
        (str(chat_id), FEATURE, source, expires, stamp, by),
    )
    connection.commit()
    return int(cursor.lastrowid)


def revoke(
    connection: sqlite3.Connection,
    chat_id: str | int,
    *,
    now: float | None = None,
) -> int:
    """Отзывает активные права на аналитику."""
    stamp = time.time() if now is None else now
    cursor = connection.execute(
        """
        UPDATE entitlements SET revoked_at = ?
        WHERE chat_id = ? AND feature = ? AND revoked_at IS NULL
          AND (expires_at IS NULL OR expires_at > ?)
        """,
        (stamp, str(chat_id), FEATURE, stamp),
    )
    connection.commit()
    return int(cursor.rowcount)


def open_readonly(path: str | Path) -> sqlite3.Connection | None:
    """Read-only соединение; None, если базы ещё нет."""
    target = Path(path)
    if not target.exists():
        return None
    connection = sqlite3.connect(f"file:{target}?mode=ro", uri=True, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    return connection
