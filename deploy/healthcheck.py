"""Мониторинг «Радара объявлений»: пишет владельцу, если что-то сломалось.

Запускается таймером olx-monitor.timer раз в 5 минут (по образцу
tiktokbot-monitor у TikTok-бота). Проверяет:
- сервисы olx-watcher и olx-miniapp активны;
- приложение отвечает на /health;
- публичные поиски опрашиваются: если есть хоть один поиск с активным
  доступом, последний опрос OLX был не дольше FEED_STALE_MINUTES назад.

О проблеме пишет не чаще раза в час, а когда всё починилось — один раз
сообщает, что работает снова. Отметки хранятся в таблице meta.

Руками: ./venv/bin/python deploy/healthcheck.py
"""
from __future__ import annotations

import html
import os
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from olx_watcher import STATE_PATH, load_config, load_dotenv, safe_error, telegram_request  # noqa: E402

UNITS = ("olx-watcher", "olx-miniapp")
APP_HEALTH = os.environ.get("MINIAPP_HEALTH_URL", "http://127.0.0.1:5051/health")
FEED_STALE_MINUTES = 20
ALERT_EVERY = 3600


def unit_problems() -> list[str]:
    problems = []
    for unit in UNITS:
        state = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True).stdout.strip()
        if state != "active":
            problems.append(f"сервис {unit}: {state or 'не найден'}")
    return problems


def app_problems(retry_after: float = 10) -> list[str]:
    """Не ответило — перепроверяем через 10 с: таймер мог попасть ровно в перезапуск."""
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(APP_HEALTH, timeout=5) as response:
                if response.status == 200:
                    return []
                problem = f"приложение ответило {response.status}"
        except OSError as error:
            problem = f"приложение не отвечает: {getattr(error, 'reason', error)}"
        if attempt == 1:
            time.sleep(retry_after)
    return [problem]


def feed_problems(connection: sqlite3.Connection, owner_ids: set[str]) -> list[str]:
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"watches", "users", "feed_urls"} <= tables:
        return []
    now = int(time.time())
    marks = ",".join("?" * len(owner_ids)) or "''"
    waiting = connection.execute(
        f"SELECT COUNT(*) FROM watches w JOIN users u USING(chat_id) WHERE w.paused=0 "
        f"AND (u.paid_until>? OR u.chat_id IN ({marks}))", (now, *owner_ids)).fetchone()[0]
    if not waiting:
        return []
    last = connection.execute("SELECT MAX(last_polled) FROM feed_urls").fetchone()[0]
    if last is None:
        return []  # поиски только что добавлены, первого опроса ещё не было
    minutes = (now - last) // 60
    return [f"OLX не опрашивался {minutes} мин. (поисков ждут: {waiting})"] if minutes > FEED_STALE_MINUTES else []


def meta(connection: sqlite3.Connection, key: str, default: str = "") -> str:
    row = connection.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_meta(connection: sqlite3.Connection, key: str, value: str) -> None:
    connection.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, value))
    connection.commit()


def analytics_problems(cfg=None) -> list[str]:
    """Свежесть аналитики и грубые ошибки OLX. Выключенный контур не проверяем."""
    from analytics import config as analytics_config

    cfg = cfg or analytics_config.load()
    if not cfg.enabled:
        return []
    if not cfg.db_path.exists():
        return ["аналитика: база ещё не создана"]

    try:
        connection = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True, timeout=5)
        connection.row_factory = sqlite3.Row
    except sqlite3.Error as error:
        return [f"аналитика: база недоступна ({error})"]

    problems: list[str] = []
    try:
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "ads" not in tables:
            return ["аналитика: схема не создана"]

        now = time.time()
        last = connection.execute("SELECT MAX(last_seen) FROM ads").fetchone()[0]
        if last is None:
            problems.append("аналитика: нет ни одного объявления")
        else:
            minutes = int((now - float(last)) // 60)
            allowed = max(30, cfg.collector.new_every_seconds // 60 * 3)
            if minutes > allowed:
                problems.append(f"аналитика: сбор не обновлялся {minutes} мин.")

        if cfg.pageviews.enabled and "view_snapshots" in tables:
            last_view = connection.execute("SELECT MAX(ts) FROM view_snapshots").fetchone()[0]
            if last_view is not None:
                hours = (now - float(last_view)) / 3600
                allowed_hours = cfg.pageviews.every_hours * 2 + 1
                if hours > allowed_hours:
                    problems.append(f"аналитика: просмотры не снимались {hours:.0f} ч.")

        if "market_daily" in tables:
            last_day = connection.execute("SELECT MAX(day) FROM market_daily").fetchone()[0]
            import datetime as _dt
            today = _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=5))).date()
            if last_day is None:
                first_ts = connection.execute("SELECT MIN(first_seen) FROM ads").fetchone()[0]
                if first_ts is not None and now - float(first_ts) > 2 * 86400:
                    problems.append("аналитика: дневные агрегаты не построены")
            else:
                try:
                    stale_days = (today - _dt.date.fromisoformat(str(last_day))).days
                except ValueError:
                    stale_days = 99
                if stale_days > 2:
                    problems.append(f"аналитика: дневные агрегаты устарели на {stale_days} дн.")

        if "ads" in tables and "group_key" in {r[1] for r in connection.execute("PRAGMA table_info(ads)")}:
            try:
                from analytics.quality import scan_summary
                suspicious = scan_summary(connection)
                if suspicious["brand_mismatch"]:
                    problems.append(
                        f"аналитика: несовпадение бренда у {suspicious['brand_mismatch']} объявлений"
                    )
            except Exception:
                pass

        if "request_log" in tables:
            failures = connection.execute(
                "SELECT COUNT(*) FROM request_log "
                "WHERE ok = 0 AND ts > ? AND status IN (403, 429)",
                (now - 3600,),
            ).fetchone()[0]
            if failures >= 5:
                problems.append(f"аналитика: {failures} ответов 403/429 за час")
    finally:
        connection.close()
    return problems


def main() -> int:
    load_dotenv(ROOT / ".env")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    owners = {c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()}
    connection = sqlite3.connect(STATE_PATH, timeout=10)
    connection.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    problems = unit_problems() + app_problems()
    if load_config().get("feed", {}).get("enabled"):
        problems += feed_problems(connection, owners)
    problems += analytics_problems()
    failing = meta(connection, "monitor_failing") == "1"
    now = int(time.time())
    text = ""
    alert = bool(problems) and now - int(meta(connection, "monitor_alert_at", "0")) >= ALERT_EVERY
    if alert:
        # Текст ошибок экранируем: «<urlopen error …>» Telegram принимал за HTML-тег
        # и отвергал всё сообщение.
        text = "🚨 <b>Радар объявлений: проблема</b>\n" + "\n".join(f"• {html.escape(p)}" for p in problems)
    elif not problems and failing:
        text = "✅ <b>Радар объявлений снова работает</b>"
    delivered = False
    for owner in owners:
        if text:
            try:
                telegram_request(token, "sendMessage", chat_id=owner, text=text, parse_mode="HTML")
                delivered = True
            except Exception as error:  # мониторинг не должен падать из-за Telegram
                print(f"Не отправлено: {safe_error(error)}")
    if alert and delivered:  # отметку ставим, только если тревога реально дошла
        set_meta(connection, "monitor_alert_at", str(now))
    set_meta(connection, "monitor_failing", "1" if problems else "0")
    print("; ".join(problems) or "OK")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
