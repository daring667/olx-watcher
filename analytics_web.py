"""Read-only веб аналитики для подписчиков.

Отдельное приложение (порт по умолчанию 127.0.0.1:5052): наружу выставляется
только через Tailscale Funnel после привязки домена бота в BotFather.
Вход — Telegram Login Widget; подпись и `auth_date` проверяются на сервере,
право на аналитику — серверно по подписке/entitlements. Показываются только
агрегаты из `market_daily`: без контактов продавцов, названий объявлений
и админ-действий.

Запуск: python analytics_web.py
"""
from __future__ import annotations

import hashlib
import hmac
import os
import sqlite3
import statistics
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta
from html import escape
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from flask import Flask, abort, redirect, render_template_string, request, session, url_for

import olx_watcher as w
from analytics import config as analytics_config
from analytics import entitlements as ent

ROOT = Path(__file__).resolve().parent
TZ = ZoneInfo("Asia/Almaty")
app = Flask(__name__)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=False,  # за Funnel/HTTPS снаружи; локально — http
    PERMANENT_SESSION_LIFETIME=86400,
)

CATEGORIES = [
    ("gpu", "Видеокарты"), ("cpu", "Процессоры"), ("mb", "Материнские платы"),
    ("ram", "Память"), ("storage", "Накопители"), ("psu", "Блоки питания"),
    ("case", "Корпуса"), ("monitor", "Мониторы"), ("cooling", "Охлаждение"),
]
PERIODS = {"7": 7, "30": 30, "90": 90, "365": 365, "all": None}
CACHE_TTL = 60

_cache: dict[str, tuple[float, object]] = {}
_rate: dict[str, deque[float]] = defaultdict(deque)


def _env() -> tuple[str, str, set[str]]:
    w.load_dotenv(ROOT / ".env")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    username = (os.environ.get("ANALYTICS_BOT_USERNAME")
                or os.environ.get("TELEGRAM_BOT_USERNAME") or "").lstrip("@")
    owners = {c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()}
    secret = os.environ.get("ANALYTICS_WEB_SECRET") or hashlib.sha256(
        f"{token}:analytics-web".encode()).hexdigest()
    app.secret_key = secret
    return token, username, owners


def watcher_path() -> Path:
    return ROOT / "data" / "watcher.sqlite3"


def analytics_db_path() -> Path:
    return analytics_config.load().db_path


def validate_telegram_login(params: dict, token: str, *, max_age: int = 86400,
                            now: float | None = None) -> dict | None:
    """Проверяет подпись Telegram Login и свежесть auth_date."""
    stamp = time.time() if now is None else now
    received_hash = params.get("hash", "")
    if not token or not received_hash or "auth_date" not in params:
        return None
    try:
        auth_date = int(params["auth_date"])
    except (TypeError, ValueError):
        return None
    if auth_date > stamp + 300 or stamp - auth_date > max_age:
        return None
    check = "\n".join(f"{k}={params[k]}" for k in sorted(params) if k != "hash")
    secret = hashlib.sha256(token.encode()).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received_hash):
        return None
    return params


def _rate_limited(key: str, limit: int, window: int = 60) -> bool:
    stamp = time.time()
    hits = _rate[key]
    while hits and hits[0] < stamp - window:
        hits.popleft()
    if len(hits) >= limit:
        return True
    hits.append(stamp)
    return False


def _check_rate() -> None:
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "?").split(",")[0].strip()
    chat_id = session.get("chat_id", "anon")
    if _rate_limited(f"ip:{ip}", 120) or _rate_limited(f"user:{chat_id}:{ip}", 60):
        abort(429)


@app.before_request
def _guard():
    if request.path.startswith("/health"):
        return None
    _check_rate()
    if request.path.startswith(("/login", "/auth/telegram")):
        return None
    if not session.get("chat_id"):
        return redirect(url_for("login"))
    return None


@app.after_request
def _headers(response):
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self' https://telegram.org; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-src https://oauth.telegram.org",
    )
    response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


def _access(chat_id: str) -> tuple[bool, str]:
    token, _username, owners = _env()
    del token
    watcher = ent.open_readonly(watcher_path())
    analytics = ent.open_readonly(analytics_db_path())
    try:
        return ent.has_access(chat_id, watcher_conn=watcher, analytics_conn=analytics, owner_ids=owners)
    finally:
        for conn in (watcher, analytics):
            if conn is not None:
                conn.close()


def _require_access() -> str:
    chat_id = str(session.get("chat_id", ""))
    allowed, _source = _access(chat_id)
    if not allowed:
        abort(403)
    return chat_id


def _analytics_conn() -> sqlite3.Connection | None:
    return ent.open_readonly(analytics_db_path())


def _cached(key: str, loader):
    stamp = time.time()
    hit = _cache.get(key)
    if hit and stamp - hit[0] < CACHE_TTL:
        return hit[1]
    value = loader()
    _cache[key] = (stamp, value)
    return value


CSS = """
body{margin:0;font:15px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;background:#f4f4f2;color:#111}
main{max-width:1000px;margin:0 auto;padding:24px 16px 48px}
a{color:#2a78d6}.card{background:#fff;border:1px solid #e4e3df;border-radius:14px;padding:16px;margin:12px 0}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px}
.tile .v{font-size:26px;font-weight:700}.tile .l{color:#666;font-size:13px}
.chips a{display:inline-block;padding:6px 14px;border-radius:99px;background:#fff;border:1px solid #ddd;color:#333;text-decoration:none;margin:2px}
.chips a.on{background:#2a78d6;border-color:#2a78d6;color:#fff}
table{width:100%;border-collapse:collapse}th,td{padding:8px;border-bottom:1px solid #eee;text-align:left}
td.num,th.num{text-align:right}button{font:inherit;font-weight:600;border:0;border-radius:9px;padding:8px 16px;background:#2a78d6;color:#fff;cursor:pointer}
.muted{color:#888}.empty{padding:32px;text-align:center;color:#888}
a.tilelink{text-decoration:none;color:inherit;display:block}
a.tilelink .card{height:100%;box-sizing:border-box}
"""

LOGIN_PAGE = """<!doctype html><html lang=ru><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>
<title>Аналитика OLX — вход</title><style>__CSS__</style><main><div class=card style="text-align:center">
<h1>📈 Аналитика OLX</h1><p>Рынок комплектующих ПК по Казахстану: медианные цены, ликвидность и просмотры по 9 категориям.</p>
__WIDGET__
<p class=muted>Доступ — у действующего триала и платной подписки «Радара объявлений».</p></div></main></html>"""


@app.get("/login")
def login():
    _token, username, _owners = _env()
    if username:
        widget = (
            f'<script async src="https://telegram.org/js/telegram-widget.js?22" '
            f'data-telegram-login="{escape(username, quote=True)}" data-size="large" '
            f'data-auth-url="/auth/telegram" data-request-access="write"></script>'
        )
    else:
        widget = ("<p>Вход через Telegram настраивается владельцем: укажите "
                  "<code>ANALYTICS_BOT_USERNAME</code> и домен в BotFather.</p>")
    return render_template_string(LOGIN_PAGE.replace("__CSS__", CSS).replace("__WIDGET__", widget))


@app.get("/auth/telegram")
def auth_telegram():
    token, _username, _owners = _env()
    params = {k: v for k, v in request.args.items()}
    user = validate_telegram_login(params, token)
    if user is None or "id" not in user:
        return "Не удалось подтвердить вход в Telegram. Попробуйте ещё раз.", 401
    session["chat_id"] = str(user["id"])
    session["name"] = user.get("first_name", "")
    session.permanent = True
    return redirect(url_for("overview"))


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.get("/health")
def health():
    return {"ok": True}


def _overview_data(cat: str, period_key: str, region: str = "", query: str = "") -> dict:
    con = _analytics_conn()
    if con is None:
        return {"ready": False}
    try:
        days = PERIODS[period_key]
        series_sql = "SELECT day, median_price, active_n, new_n, closed_n, sold_proxy_n FROM market_daily WHERE group_key=? AND region=?"
        query_params: list = [f"cat:{cat}", region]
        if days:
            series_sql += " AND day>=date('now', ?)"
            query_params.append(f"-{days} days")
        series_sql += " ORDER BY day"
        series = [dict(r) for r in con.execute(series_sql, query_params).fetchall()]

        latest = con.execute("SELECT MAX(day) FROM market_daily").fetchone()[0]
        region_names = [r[0] for r in con.execute(
            "SELECT DISTINCT region FROM market_daily WHERE group_key=? AND region != '' ORDER BY region",
            (f"cat:{cat}",),
        ).fetchall()]
        if region not in region_names:
            region = ""
        groups = []
        regions = []
        if latest:
            groups = [dict(r) for r in con.execute(
                """
                SELECT md.group_key, md.active_n, md.median_price, md.mean_price
                FROM market_daily md
                WHERE md.day=? AND md.region='' AND md.group_key LIKE ?
                ORDER BY md.active_n DESC LIMIT 30
                """,
                (latest, f"{cat}/%"),
            ).fetchall()]
            if query:
                groups = [g for g in groups if query.lower() in g["group_key"].lower()]
            regions = [dict(r) for r in con.execute(
                """
                SELECT region, active_n, median_price FROM market_daily
                WHERE day=? AND group_key=? AND region != ''
                ORDER BY active_n DESC LIMIT 20
                """,
                (latest, f"cat:{cat}"),
            ).fetchall()]
        totals = {
            "active": sum(r["active_n"] for r in series[-1:]),
            "new": sum(r["new_n"] for r in series),
            "closed": sum(r["closed_n"] for r in series),
            "sold_proxy": sum(r["sold_proxy_n"] for r in series),
            "excluded": con.execute("SELECT COUNT(*) FROM ads WHERE in_stats=0").fetchone()[0]
            if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ads'").fetchone() else 0,
        }
        return {"ready": True, "series": series, "groups": groups, "regions": regions,
                "region_names": region_names, "region": region, "totals": totals}
    finally:
        con.close()


def _line_points(series: list[dict], field: str) -> str:
    values = [r[field] for r in series if r.get(field) is not None]
    if not values:
        return ""
    width, height = 720, 160
    lo, hi = min(values), max(values)
    span = (hi - lo) or 1
    pts = []
    idx = [i for i, r in enumerate(series) if r.get(field) is not None]
    for i in idx:
        x = 8 + (width - 16) * (i / max(len(series) - 1, 1))
        y = height - 8 - (height - 16) * ((series[i][field] - lo) / span)
        pts.append(f"{x:.0f},{y:.0f}")
    return " ".join(pts)


@app.get("/")
def overview():
    _require_access()
    cat = request.args.get("cat", "gpu")
    if cat not in dict(CATEGORIES):
        cat = "gpu"
    period = request.args.get("period", "30")
    if period not in PERIODS:
        period = "30"
    region = request.args.get("region", "").strip()
    query = request.args.get("q", "").strip()
    data = _cached(f"overview:{cat}:{period}:{region}:{query}",
                    lambda: _overview_data(cat, period, region, query))
    name = dict(CATEGORIES)[cat]
    if not data.get("ready"):
        return render_template_string(
            CSS + "<main><div class='card empty'>Аналитика пока не собрана.</div></main>")
    totals = data["totals"]
    region_names = data.get("region_names") or []
    region = data.get("region") or ""

    def qs(**over):
        params = {"cat": cat, "period": period, "region": region, "q": query}
        params.update(over)
        return urlencode({k: v for k, v in params.items() if v})
    chips = "".join(
        f"<a href='/?{qs(cat=c)}' class='{'on' if c == cat else ''}'>{escape(n)}</a>"
        for c, n in CATEGORIES)
    period_chips = "".join(
        f"<a href='/?{qs(period=p)}' class='{'on' if p == period else ''}'>"
        f"{'Всё время' if p == 'all' else p + ' дн.'}</a>" for p in PERIODS)
    region_chips = (
        f"<a href='/?{qs(region='')}' class='{'on' if not region else ''}'>Весь Казахстан</a>"
        + "".join(f"<a href='/?{qs(region=r)}' class='{'on' if r == region else ''}'>{escape(r)}</a>"
                  for r in region_names))
    group_rows = "".join(
        f"<tr><td><a href='/group?{urlencode({'key': g['group_key']})}'>{escape(g['group_key'])}</a></td>"
        f"<td class=num>{g['active_n']}</td><td class=num>{g['median_price'] or '—'}</td>"
        f"<td class=num>{g['mean_price'] or '—'}</td></tr>" for g in data["groups"])
    region_rows = "".join(
        f"<tr><td>{escape(r['region'])}</td><td class=num>{r['active_n']}</td>"
        f"<td class=num>{r['median_price'] or '—'}</td></tr>" for r in data["regions"])
    median_line = _line_points(data["series"], "median_price")
    active_line = _line_points(data["series"], "active_n")
    body = f"""<!doctype html><html lang=ru><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>
<title>{escape(name)} · Аналитика OLX</title><style>{CSS}</style><main>
<form method=post action=/logout style="text-align:right"><button>Выйти</button></form>
<h1>📈 {escape(name)}</h1>
<div class=grid>
<a class=tilelink href="#groups"><div class='card tile'><div class=v>{totals['active']}</div><div class=l>Активных объявлений</div></div></a>
<a class=tilelink href="#groups"><div class='card tile'><div class=v>{totals['new']}</div><div class=l>Новых за период</div></div></a>
<a class=tilelink href="#groups"><div class='card tile'><div class=v>{totals['closed']}</div><div class=l>Снято за период</div></div></a>
<a class=tilelink href="/excluded"><div class='card tile'><div class=v>{totals.get('excluded', 0)}</div><div class=l>Исключено из статистики (подробнее)</div></div></a>
</div>
<div class=chips>{chips}</div><div class=chips>{period_chips}</div><div class=chips>{region_chips}</div>
<form method=get style="margin:8px 0"><input type=hidden name=cat value="{escape(cat, quote=True)}"><input type=hidden name=period value="{escape(period, quote=True)}"><input type=hidden name=region value="{escape(region, quote=True)}"><input name=q value="{escape(query, quote=True)}" placeholder="группа: rtx3060…"> <button>Найти группу</button></form>
<div class=card><h3>Медианная цена, ₸</h3>{f'<svg viewBox="0 0 720 160" width="100%"><polyline points="{median_line}" fill=none stroke="#2a78d6" stroke-width=2/></svg>' if median_line else '<p class=muted>Нет данных</p>'}</div>
<div class=card><h3>Активных объявлений</h3>{f'<svg viewBox="0 0 720 160" width="100%"><polyline points="{active_line}" fill=none stroke="#2a78d6" stroke-width=2/></svg>' if active_line else '<p class=muted>Нет данных</p>'}</div>
<div class=card id=groups><h3>Группы</h3><table><tr><th>Группа</th><th class=num>Активных</th><th class=num>Медиана, ₸</th><th class=num>Средняя, ₸</th></tr>{group_rows or '<tr><td colspan=4 class=muted>Пока пусто</td></tr>'}</table></div>
<div class=card><h3>Регионы</h3><table><tr><th>Регион</th><th class=num>Активных</th><th class=num>Медиана, ₸</th></tr>{region_rows or '<tr><td colspan=3 class=muted>Пока пусто</td></tr>'}</table></div>
<p class=muted>Только агрегаты рынка. «Оценка продаж» — прокси по раннему снятию, не факт сделки.</p>
</main></html>"""
    return body


@app.get("/excluded")
def excluded_page():
    """Только агрегаты: сколько и почему исключено из статистики (без карточек объявлений)."""
    _require_access()
    labels = {
        "budget": "Договорная цена", "negotiable": "Торг (цена договорная)",
        "exchange": "Обмен", "foreign": "Валюта не KZT", "free": "Бесплатно / 0",
        "symbolic": "Символическая цена", "outlier": "Выброс MAD",
        "unknown_price": "Нет цены", "not_accepted": "Не принято классификатором",
        "other": "Прочее",
    }
    case_sql = """
    CASE
      WHEN intent='exchange' THEN 'exchange'
      WHEN currency IS NOT NULL AND currency!='KZT' THEN 'foreign'
      WHEN price IS NULL THEN 'unknown_price'
      WHEN price<=0 THEN 'free'
      WHEN price<=1000 THEN 'symbolic'
      WHEN price_kind='budget' THEN 'budget'
      WHEN price_outlier=1 THEN 'outlier'
      WHEN price_kind='negotiable' THEN 'negotiable'
      WHEN decision IS NULL OR decision!='accepted' THEN 'not_accepted'
      ELSE 'other' END
    """

    def loader() -> list[dict]:
        con = _analytics_conn()
        if con is None:
            return []
        try:
            return [dict(r) for r in con.execute(
                f"SELECT {case_sql} AS reason, COUNT(*) c FROM ads WHERE in_stats=0 GROUP BY reason ORDER BY c DESC"
            ).fetchall()]
        finally:
            con.close()

    rows = _cached("excluded", loader)
    total = sum(r["c"] for r in rows)
    lines = "".join(
        f"<tr><td>{escape(labels.get(r['reason'], r['reason']))}</td><td class=num>{r['c']}</td>"
        f"<td class=num>{(r['c'] / total * 100):.1f}%</td></tr>" for r in rows
    ) or "<tr><td colspan=3 class=muted>Пока пусто</td></tr>"
    body = f"""<!doctype html><html lang=ru><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>
<title>Исключено из статистики · Аналитика OLX</title><style>{CSS}</style><main>
<p><a href="/">← Рынок</a></p><h1>🚫 Исключено из статистики</h1>
<p class=muted>Всего: {total}. В медианы и средние попадают только принятые объявления
с твёрдой ценой в тенге. Карточки остаются в базе аналитики и видны администратору.</p>
<div class=card><table><tr><th>Причина</th><th class=num>Объявлений</th><th class=num>Доля</th></tr>{lines}</table></div>
</main></html>"""
    return body


@app.get("/group")
def group_page():
    _require_access()
    key = request.args.get("key", "").strip()
    if not key:
        return redirect(url_for("overview"))

    def loader() -> dict:
        con = _analytics_conn()
        if con is None:
            return {"ready": False}
        try:
            series = [dict(r) for r in con.execute(
                "SELECT day, active_n, new_n, closed_n, sold_proxy_n, median_price, p25_price, p75_price, mean_price, views_delta "
                "FROM market_daily WHERE group_key=? AND region='' ORDER BY day DESC LIMIT 90",
                (key,),
            ).fetchall()]
            series.reverse()
            return {"ready": True, "series": series}
        finally:
            con.close()

    data = _cached(f"group:{key}", loader)
    if not data.get("ready") or not data["series"]:
        return render_template_string(CSS + "<main><div class='card empty'>Нет данных по группе.</div></main>")
    last = data["series"][-1]
    prices = [r["median_price"] for r in data["series"] if r["median_price"]]
    rows = "".join(
        f"<tr><td>{escape(r['day'])}</td><td class=num>{r['active_n']}</td><td class=num>{r['median_price'] or '—'}</td>"
        f"<td class=num>{r['p25_price'] or '—'}–{r['p75_price'] or '—'}</td><td class=num>{r['views_delta'] or 0}</td></tr>"
        for r in reversed(data["series"][-30:]))
    body = f"""<!doctype html><html lang=ru><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>
<title>{escape(key)} · Аналитика OLX</title><style>{CSS}</style><main>
<p><a href="/">← Рынок</a></p><h1>{escape(key)}</h1>
<div class=grid>
<div class='card tile'><div class=v>{last['active_n']}</div><div class=l>Активных</div></div>
<div class='card tile'><div class=v>{last['median_price'] or '—'}</div><div class=l>Медиана, ₸</div></div>
<div class='card tile'><div class=v>{statistics.median(prices) if prices else '—'}</div><div class=l>Медиана за 90 дней, ₸</div></div>
<div class='card tile'><div class=v>{sum(r['sold_proxy_n'] for r in data['series'])}</div><div class=l>Оценка продаж за 90 дней</div></div>
</div>
<div class=card><table><tr><th>День</th><th class=num>Активных</th><th class=num>Медиана, ₸</th><th class=num>p25–p75, ₸</th><th class=num>Просмотров Δ</th></tr>{rows}</table></div>
</main></html>"""
    return body


if __name__ == "__main__":
    _env()
    listen = os.getenv("ANALYTICS_WEB_LISTEN", "127.0.0.1:5052")
    from waitress import serve
    print(f"Аналитика для подписчиков слушает: {listen}")
    serve(app, listen=listen, threads=4)
