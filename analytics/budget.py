"""Общий бюджет запросов к OLX.

Все процессы (аналитика, watcher, публичная лента) берут разрешение из одной
таблицы `rate_budget` в `analytics.sqlite3`. Это token bucket:

* `per_minute` — сколько запросов в минуту разрешено суммарно;
* `burst` — сколько можно сделать подряд;
* `factor` — автоматическое снижение частоты после 403/429;
* `paused_until` — пауза после серии ошибок.

Если база недоступна, вызывающий код решает сам: аналитика падает, а боевой
watcher может продолжить работу (fail-open), чтобы лимитер не остановил бота.
"""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

from . import db

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "analytics.sqlite3"
DEFAULT_RATE = 20.0
DEFAULT_BURST = 5.0
BUCKET = "olx"


class BudgetTimeout(RuntimeError):
    """Запрос не получил разрешение за отведённое время."""


def _path(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    env = os.environ.get("OLX_BUDGET_DB")
    return Path(env) if env else DEFAULT_DB


_READY: set[Path] = set()


def _open(path: str | Path | None = None) -> sqlite3.Connection:
    # Схема создаётся лениво: первый же запрос в процессе готовит таблицы.
    target = _path(path)
    if target not in _READY:
        db.init(target)
        _READY.add(target)
    connection = db.connect(target)
    connection.isolation_level = None  # управляем транзакциями сами
    return connection


def _ensure_row(connection: sqlite3.Connection, rate: float, burst: float, now: float) -> None:
    connection.execute(
        "INSERT OR IGNORE INTO rate_budget"
        "(name, tokens, updated_at, rate_per_min, burst, factor, paused_until) "
        "VALUES(?, ?, ?, ?, ?, 1.0, 0.0)",
        (BUCKET, burst, now, rate, burst),
    )


def acquire(
    service: str,
    kind: str,
    cost: float = 1.0,
    *,
    db_path: str | Path | None = None,
    rate_per_min: float | None = None,
    burst: float | None = None,
    max_wait: float = 120.0,
) -> float:
    """Берёт `cost` токенов. Возвращает, сколько секунд пришлось ждать.

    Бросает `BudgetTimeout`, если разрешение не получено за `max_wait`.
    """
    rate = DEFAULT_RATE if rate_per_min is None else float(rate_per_min)
    burst_size = DEFAULT_BURST if burst is None else float(burst)
    if rate <= 0:
        raise ValueError("rate_per_min должен быть больше нуля")

    started = time.monotonic()
    while True:
        connection = _open(db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            now = time.time()
            _ensure_row(connection, rate, burst_size, now)
            row = connection.execute(
                "SELECT tokens, updated_at, rate_per_min, burst, factor, paused_until "
                "FROM rate_budget WHERE name = ?",
                (BUCKET,),
            ).fetchone()
            tokens = float(row["tokens"])
            updated = float(row["updated_at"])
            effective_rate = float(row["rate_per_min"]) * float(row["factor"])
            bucket_size = float(row["burst"])
            paused_until = float(row["paused_until"])

            if rate_per_min is not None:
                effective_rate = rate * float(row["factor"])
                bucket_size = burst_size
                connection.execute(
                    "UPDATE rate_budget SET rate_per_min = ?, burst = ? WHERE name = ?",
                    (rate, burst_size, BUCKET),
                )

            tokens = min(bucket_size, tokens + max(0.0, now - updated) * effective_rate / 60.0)

            if now < paused_until:
                connection.execute(
                    "UPDATE rate_budget SET tokens = ?, updated_at = ? WHERE name = ?",
                    (tokens, now, BUCKET),
                )
                connection.execute("COMMIT")
                wait = min(paused_until - now, 5.0)
            elif tokens >= cost:
                connection.execute(
                    "UPDATE rate_budget SET tokens = ?, updated_at = ? WHERE name = ?",
                    (tokens - cost, now, BUCKET),
                )
                connection.execute("COMMIT")
                return time.monotonic() - started
            else:
                connection.execute(
                    "UPDATE rate_budget SET tokens = ?, updated_at = ? WHERE name = ?",
                    (tokens, now, BUCKET),
                )
                connection.execute("COMMIT")
                wait = min((cost - tokens) * 60.0 / effective_rate, 5.0)
        except Exception:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            connection.close()

        if time.monotonic() - started + wait > max_wait:
            raise BudgetTimeout(f"{service}/{kind}: бюджет не получен за {max_wait:.0f} с")
        time.sleep(wait)


def record_request(
    service: str,
    kind: str,
    *,
    status: int | None = None,
    latency_ms: int | None = None,
    ok: bool = True,
    note: str | None = None,
    db_path: str | Path | None = None,
) -> None:
    """Пишет строку в `request_log`; успешные запросы постепенно возвращают частоту."""
    now = time.time()
    connection = _open(db_path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        _ensure_row(connection, DEFAULT_RATE, DEFAULT_BURST, now)
        connection.execute(
            "INSERT INTO request_log(ts, service, kind, status, latency_ms, ok, note) "
            "VALUES(?, ?, ?, ?, ?, ?, ?)",
            (now, service, kind, status, latency_ms, 1 if ok else 0, note),
        )
        if ok:
            connection.execute(
                "UPDATE rate_budget SET factor = MIN(1.0, factor + 0.005) WHERE name = ?",
                (BUCKET,),
            )
        # Семь дней истории достаточно для суточного бюджета и диагностики.
        connection.execute("DELETE FROM request_log WHERE ts < ?", (now - 7 * 86400,))
        connection.execute("COMMIT")
    except Exception:
        try:
            connection.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        connection.close()


def penalize(
    service: str,
    kind: str,
    *,
    status: int | None = None,
    db_path: str | Path | None = None,
    base_seconds: float = 120.0,
    max_seconds: float = 3600.0,
) -> float:
    """403/429: пауза 2 → 4 → 8 … до часа и снижение частоты.

    Возвращает, на сколько секунд выставлена пауза.
    """
    now = time.time()
    connection = _open(db_path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        _ensure_row(connection, DEFAULT_RATE, DEFAULT_BURST, now)
        errors = connection.execute(
            "SELECT COUNT(*) FROM request_log WHERE ok = 0 AND ts > ?",
            (now - 600,),
        ).fetchone()[0]
        pause = min(base_seconds * (2 ** max(0, errors - 1)), max_seconds)
        connection.execute(
            "UPDATE rate_budget "
            "SET paused_until = MAX(paused_until, ?), factor = MAX(0.25, factor * 0.8) "
            "WHERE name = ?",
            (now + pause, BUCKET),
        )
        connection.execute("COMMIT")
        return pause
    except Exception:
        try:
            connection.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        connection.close()
