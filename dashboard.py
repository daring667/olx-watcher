"""Панель «Радара объявлений».

Два раздела:
- 💼 Платный бот (главная) — обзор с цифрами и графиками, пользователи с
  карточками и продлением доступа, оплаты с подтверждением чеков, поиски и
  популярные запросы, лента отправленного, журнал действий;
- 🎮 Личный режим (/gpu/…) — видеокарты: отсеянные с причиной, прошедшие
  фильтр, майнинговые, рынок по моделям, история цены.

Панель слушает только localhost и адрес Tailscale (DASHBOARD_LISTEN), в
интернет не выставлена. Действия (подтвердить чек, продлить доступ) шлют
пользователю те же сообщения, что и бот.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from datetime import datetime, timedelta
from html import escape
from pathlib import Path
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

from flask import Flask, abort, redirect, request

ROOT = Path(__file__).parent
DB = ROOT / "data" / "watcher.sqlite3"
TZ = ZoneInfo("Asia/Almaty")  # сервер живёт в UTC, а смотрим мы по алматинскому времени
app = Flask(__name__)

# --- Оформление -------------------------------------------------------------
STYLE = """<style>
:root{color-scheme:light;
 --bg:#f4f4f2;--surface:#fcfcfb;--surface-2:#f0efec;--line:#e4e3df;
 --text:#0b0b0b;--text-2:#52514e;--muted:#8a8984;
 --accent:#2a78d6;--accent-soft:#e3eefb;--series:#2a78d6;
 --good:#1a7f37;--good-soft:#e2f3e6;--warn:#9a6700;--warn-soft:#fbf0d5;--bad:#c42b2b;--bad-soft:#fbe4e3;
 --shadow:0 1px 2px rgba(0,0,0,.04),0 1px 8px rgba(0,0,0,.04)}
@media(prefers-color-scheme:dark){:root:where(:not([data-theme=light])){color-scheme:dark;
 --bg:#121211;--surface:#1a1a19;--surface-2:#242422;--line:#2e2e2b;
 --text:#ffffff;--text-2:#c3c2b7;--muted:#8f8e86;
 --accent:#3987e5;--accent-soft:#1d2c40;--series:#3987e5;
 --good:#4cc76d;--good-soft:#173322;--warn:#e0a83a;--warn-soft:#352a12;--bad:#ef6b6b;--bad-soft:#3a1c1c;
 --shadow:none}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 -apple-system,BlinkMacSystemFont,"SF Pro Text","Segoe UI",Roboto,sans-serif}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.layout{display:flex;min-height:100vh}
aside{width:232px;flex:none;background:var(--surface);border-right:1px solid var(--line);padding:18px 12px;position:sticky;top:0;height:100vh;overflow-y:auto}
.brand{display:flex;align-items:center;gap:10px;font-weight:700;font-size:15px;padding:0 8px 16px}
.brand span{width:30px;height:30px;border-radius:9px;display:grid;place-items:center;background:linear-gradient(135deg,#1c1f4a,#40207a);color:#3cf0b4}
.section{font-size:11px;font-weight:600;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);padding:14px 10px 6px}
aside a{display:flex;align-items:center;gap:9px;padding:7px 10px;border-radius:8px;color:var(--text-2);font-weight:500}
aside a:hover{background:var(--surface-2);text-decoration:none}
aside a.on{background:var(--accent-soft);color:var(--accent)}
aside .count{margin-left:auto;background:var(--bad);color:#fff;border-radius:99px;font-size:11px;padding:0 7px;font-weight:600}
main{flex:1;min-width:0;padding:24px 28px 48px;max-width:1280px}
h1{font-size:22px;margin:0 0 4px}.sub{color:var(--text-2);margin:0 0 20px}
h2{font-size:15px;margin:26px 0 10px}
.grid{display:grid;gap:12px}.g4{grid-template-columns:repeat(4,minmax(0,1fr))}.g3{grid-template-columns:repeat(3,minmax(0,1fr))}.g2{grid-template-columns:repeat(2,minmax(0,1fr))}
.card{background:var(--surface);border:1px solid var(--line);border-radius:14px;padding:16px;box-shadow:var(--shadow);min-width:0}
.tile .v{font-size:26px;font-weight:700;letter-spacing:-.01em;line-height:1.15}
.tile .l{color:var(--text-2);font-size:13px;margin-top:2px}.tile .d{color:var(--muted);font-size:12px;margin-top:6px}
.tile.hero{background:linear-gradient(135deg,var(--accent-soft),var(--surface))}
.chart{width:100%;height:170px;position:relative}.chart svg{width:100%;height:100%;display:block;overflow:visible}
.chart-title{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:8px}
.chart-title b{font-size:14px}.chart-title span{color:var(--muted);font-size:12px}
.tip{position:fixed;pointer-events:none;background:var(--text);color:var(--surface);padding:6px 9px;border-radius:8px;font-size:12px;white-space:nowrap;z-index:9;display:none}
.table-wrap{overflow-x:auto;border:1px solid var(--line);border-radius:14px;background:var(--surface);box-shadow:var(--shadow)}
table{width:100%;border-collapse:collapse}
th,td{padding:10px 12px;text-align:left;vertical-align:top;border-bottom:1px solid var(--line)}
tr:last-child td{border-bottom:0}
th{background:var(--surface-2);font-size:12px;font-weight:600;color:var(--text-2);position:sticky;top:0;white-space:nowrap}
th a{color:inherit}td.num,th.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
tbody tr:hover td{background:var(--surface-2)}
.muted{color:var(--muted)}.small{font-size:12px}.nowrap{white-space:nowrap}
.pill{display:inline-flex;align-items:center;gap:4px;padding:1px 8px;border-radius:99px;font-size:12px;font-weight:600;white-space:nowrap;background:var(--surface-2);color:var(--text-2)}
.pill.good{background:var(--good-soft);color:var(--good)}.pill.warn{background:var(--warn-soft);color:var(--warn)}
.pill.bad{background:var(--bad-soft);color:var(--bad)}.pill.accent{background:var(--accent-soft);color:var(--accent)}
.toolbar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:12px}
.toolbar .chips a{padding:6px 11px;border-radius:99px;background:var(--surface);border:1px solid var(--line);color:var(--text-2);font-weight:500;display:inline-block;margin:0 4px 4px 0}
.toolbar .chips a.on{background:var(--accent);border-color:var(--accent);color:#fff}
input,select,textarea{font:inherit;color:var(--text);background:var(--surface);border:1px solid var(--line);border-radius:9px;padding:7px 10px}
button,.btn{font:inherit;font-weight:600;border:0;border-radius:9px;padding:7px 12px;cursor:pointer;background:var(--accent);color:#fff;display:inline-block}
button.ghost,.btn.ghost{background:var(--surface-2);color:var(--text)}button.danger{background:var(--bad-soft);color:var(--bad)}
form.inline{display:inline-flex;gap:6px;align-items:center;flex-wrap:wrap;margin:0}
.kv{display:grid;grid-template-columns:150px 1fr;gap:6px 14px}.kv dt{color:var(--text-2)}.kv dd{margin:0}
.funnel .row{display:grid;grid-template-columns:160px 1fr 70px;gap:10px;align-items:center;margin:8px 0}
.funnel .bar{height:22px;border-radius:0 4px 4px 0;background:var(--series);min-width:2px}
.list{margin:0;padding:0;list-style:none}.list li{padding:8px 0;border-bottom:1px solid var(--line);display:flex;gap:10px;justify-content:space-between}
.list li:last-child{border-bottom:0}
.notice{padding:10px 14px;border-radius:10px;background:var(--good-soft);color:var(--good);margin-bottom:14px;font-weight:500}
.reasons{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 14px}
.reason{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:8px 12px;color:var(--text)}
.reason b{display:block;font-size:18px}
details.reason summary{cursor:pointer;list-style:none}details.reason summary::-webkit-details-marker{display:none}
.subs{display:flex;flex-direction:column;margin-top:6px;max-height:260px;overflow:auto}.subs a{padding:3px 0;font-size:13px}
.field{display:flex;flex-direction:column;gap:4px;margin-bottom:10px}
.field label{font-size:12px;font-weight:600;color:var(--text-2)}
.field textarea{width:100%;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px;line-height:1.4}
.presets{display:flex;gap:6px;flex-wrap:wrap;margin-top:4px}
.presets button{padding:3px 9px;font-size:12px}
tr.gone td{opacity:.5}
.empty{padding:28px;text-align:center;color:var(--muted)}
@media(max-width:900px){.layout{display:block}aside{position:static;width:auto;height:auto;display:flex;overflow-x:auto;padding:10px;gap:4px;border-right:0;border-bottom:1px solid var(--line)}
 .brand,.section{display:none}aside a{white-space:nowrap}main{padding:16px}.g4,.g3{grid-template-columns:repeat(2,minmax(0,1fr))}.g2{grid-template-columns:1fr}
 .kv{grid-template-columns:1fr}.funnel .row{grid-template-columns:110px 1fr 50px}}
</style>"""

# Маленькая библиотека графиков: столбцы и линия в SVG, подсказка при наведении.
# Один ряд — один цвет (--series), подписи — цветом текста, сетка — приглушённо.
CHARTS = """<div class=tip id=tip></div><script>
const tip=document.getElementById('tip');
function showTip(e,html){tip.innerHTML=html;tip.style.display='block';tip.style.left=(e.clientX+12)+'px';tip.style.top=(e.clientY-34)+'px'}
function hideTip(){tip.style.display='none'}
function nice(max){if(max<=0)return 1;const p=Math.pow(10,Math.floor(Math.log10(max)));for(const m of[1,2,2.5,5,10])if(m*p>=max)return m*p;return 10*p}
function chart(el){
 const d=JSON.parse(el.dataset.points),kind=el.dataset.kind||'bar',fmt=el.dataset.fmt||'',W=Math.max(el.clientWidth,200),H=el.clientHeight||170,L=46,B=22,T=8;
 const max=nice(Math.max(...d.map(p=>p[1]),0)),n=d.length,step=(W-L)/n,gap=Math.min(4,step*.25);
 const f=v=>fmt==='money'?v.toLocaleString('ru-RU')+' ₸':v.toLocaleString('ru-RU');
 const y=v=>T+(H-T-B)*(1-v/max);let s='';
 for(let i=0;i<=2;i++){const v=max*i/2,yy=y(v);s+=`<line x1=${L} x2=${W} y1=${yy} y2=${yy} stroke="var(--line)"/><text x=${L-6} y=${yy+4} text-anchor=end font-size=11 fill="var(--muted)">${fmt==='money'&&v>=1000?(v/1000).toLocaleString('ru-RU')+'к':v.toLocaleString('ru-RU')}</text>`}
 d.forEach((p,i)=>{if(i%Math.ceil(n/6)===0||i===n-1)s+=`<text x=${L+step*i+step/2} y=${H-5} text-anchor=middle font-size=11 fill="var(--muted)">${p[0]}</text>`});
 if(kind==='line'){const pts=d.map((p,i)=>`${L+step*i+step/2},${y(p[1])}`).join(' ');
  s+=`<polyline points="${pts}" fill=none stroke="var(--series)" stroke-width=2 stroke-linejoin=round stroke-linecap=round/>`;
  d.forEach((p,i)=>s+=`<circle cx=${L+step*i+step/2} cy=${y(p[1])} r=4 fill="var(--series)" stroke="var(--surface)" stroke-width=2 opacity=${i===n-1?1:0} class=pt />`)}
 else d.forEach((p,i)=>{const h=Math.max(H-B-y(p[1]),p[1]>0?2:0),x=L+step*i+gap/2,w=Math.max(step-gap,1),top=H-B-h,r=Math.min(4,w/2,h);
  s+=h?`<path d="M${x},${H-B}V${top+r}Q${x},${top} ${x+r},${top}H${x+w-r}Q${x+w},${top} ${x+w},${top+r}V${H-B}Z" fill="var(--series)"/>`:''});
 d.forEach((p,i)=>s+=`<rect x=${L+step*i} y=${T} width=${step} height=${H-T-B} fill=transparent data-i=${i} />`);
 el.innerHTML=`<svg viewBox="0 0 ${W} ${H}" role=img aria-label="${el.dataset.label||''}">${s}</svg>`;
 el.querySelectorAll('rect[data-i]').forEach(r=>{const p=d[+r.dataset.i];
  r.addEventListener('mousemove',e=>showTip(e,`<b>${f(p[1])}</b> · ${p[2]||p[0]}`));r.addEventListener('mouseleave',hideTip)})}
const drawAll=()=>document.querySelectorAll('.chart[data-points]').forEach(chart);drawAll();
let rz;addEventListener('resize',()=>{clearTimeout(rz);rz=setTimeout(drawAll,150)});
</script>"""

NAV = [
    ("💼 Платный бот", [("/", "📊", "Обзор"), ("/users", "👥", "Пользователи"), ("/payments", "💳", "Оплаты"),
                        ("/searches", "🔎", "Поиски"), ("/deliveries", "📨", "Отправленное"), ("/events", "🧾", "Журнал")]),
    ("🎮 Личный режим", [("/gpu", "🚫", "Отсеянные"), ("/gpu/passed", "✅", "Прошли фильтр"),
                         ("/gpu/today", "🆕", "За сегодня"), ("/gpu/mining", "⛏", "Майнинговые"),
                         ("/gpu/market", "📈", "Рынок"), ("/gpu/all", "📋", "Все объявления"),
                         ("/gpu/settings", "⚙️", "Настройки поиска")]),
    ("📊 Аналитика", [("/analytics", "📈", "Рынок"), ("/analytics/queue", "🗂", "Очередь проверки"),
                      ("/analytics/excluded", "🚫", "Исключено из статистики"),
                      ("/analytics/quality", "🎯", "Качество данных"), ("/analytics/settings", "⚙", "Настройки сбора")]),
]


def layout(title: str, active: str, body: str, subtitle: str = "") -> str:
    pending = 0
    try:
        con = connect()
        if table_exists(con, "payments"):
            pending = con.execute("SELECT COUNT(*) FROM payments WHERE status='pending'").fetchone()[0]
        con.close()
    except sqlite3.Error:
        pass
    links = []
    for section, items in NAV:
        links.append(f"<div class=section>{escape(section)}</div>")
        for href, icon, name in items:
            badge = f"<span class=count>{pending}</span>" if href == "/payments" and pending else ""
            links.append(f"<a href='{href}' class='{'on' if href == active else ''}'>{icon} {escape(name)}{badge}</a>")
    notice = request.args.get("ok", "")
    return (f"<!doctype html><html lang=ru><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{escape(title)} · Радар</title>{STYLE}<div class=layout><aside><div class=brand><span>◎</span>Радар объявлений</div>"
            f"{''.join(links)}</aside><main><h1>{escape(title)}</h1>"
            f"{f'<p class=sub>{subtitle}</p>' if subtitle else '<div style=height:14px></div>'}"
            f"{f'<div class=notice>✅ {escape(notice)}</div>' if notice else ''}{body}</main></div>{CHARTS}</html>")


# --- Данные -----------------------------------------------------------------
def connect() -> sqlite3.Connection:
    DB.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB, timeout=10)
    # Бот пишет в базу почти непрерывно. Без WAL читатель и писатель встают
    # в очередь друг к другу и ловят "database is locked".
    con.execute("PRAGMA journal_mode=WAL")
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    # Колонки заводит бот при старте, но панель может подняться раньше него —
    # тогда без этой проверки все страницы падали бы на отсутствующем столбце.
    if table_exists(con, "ads"):
        existing = {r[1] for r in con.execute("PRAGMA table_info(ads)")}
        for name, definition in (("reject_reason", "TEXT NOT NULL DEFAULT ''"),
                                 ("is_mining", "INTEGER NOT NULL DEFAULT 0"),
                                 ("missing_cycles", "INTEGER NOT NULL DEFAULT 0"),
                                 ("is_gone", "INTEGER NOT NULL DEFAULT 0"),
                                 ("model_rank", "INTEGER")):
            if name not in existing:
                con.execute(f"ALTER TABLE ads ADD COLUMN {name} {definition}")
                con.commit()
    return con


def table_exists(con: sqlite3.Connection, name: str) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def feed_db():
    """База платного бота (FeedDB создаёт недостающие таблицы и колонки)."""
    from feed_db import FeedDB
    return FeedDB(connect())


def analytics_path() -> Path:
    """Путь к аналитической базе из config.yaml (секция analytics.db_path)."""
    try:
        import yaml
        raw = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")) or {}
        rel = ((raw.get("analytics") or {}).get("db_path") or "data/analytics.sqlite3")
        path = Path(rel)
        return path if path.is_absolute() else ROOT / path
    except Exception:
        return ROOT / "data" / "analytics.sqlite3"


def analytics_connect():
    """Read-only соединение с аналитикой; None, пока сборщик не создал базу."""
    path = analytics_path()
    if not path.exists():
        return None
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    con.execute("PRAGMA query_only=ON")
    con.row_factory = sqlite3.Row
    return con


def money(value) -> str:
    return f"{int(value):,} ₸".replace(",", " ") if value is not None else "—"


def num(value) -> str:
    return f"{int(value or 0):,}".replace(",", " ")


def dt(ts, fmt: str = "%d.%m %H:%M") -> str:
    return datetime.fromtimestamp(ts, TZ).strftime(fmt) if ts else "—"


def ago(ts) -> str:
    if not ts:
        return "—"
    s = time.time() - ts
    if s < 60:
        return "только что"
    if s < 3600:
        return f"{int(s // 60)} мин назад"
    if s < 86400:
        return f"{int(s // 3600)} ч назад"
    return dt(ts, "%d.%m.%Y")


def days_back(n: int) -> list[datetime]:
    today = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    return [today - timedelta(days=i) for i in range(n - 1, -1, -1)]


def daily(con, sql: str, n: int = 30) -> list:
    """[(подпись, значение, полная дата)] за n дней; sql отдаёт (ts, value) построчно."""
    days = days_back(n)
    buckets = {d.date(): 0 for d in days}
    since = int(days[0].timestamp())
    for ts, value in con.execute(sql, (since,)):
        key = datetime.fromtimestamp(ts, TZ).date()
        if key in buckets:
            buckets[key] += value or 0
    return [(d.strftime("%d.%m"), buckets[d.date()], d.strftime("%d %B").lstrip("0")) for d in days]


def chart(title: str, points: list, kind: str = "bar", fmt: str = "", note: str = "") -> str:
    total = sum(p[1] for p in points)
    shown = money(total) if fmt == "money" else num(total)
    return (f"<div class=card><div class=chart-title><b>{escape(title)}</b><span>{note or f'{shown} за {len(points)} дн.'}</span></div>"
            f"<div class=chart data-kind={kind} data-fmt={fmt} data-label='{escape(title, quote=True)}' "
            f"data-points='{escape(json.dumps(points, ensure_ascii=False), quote=True)}'></div></div>")


def tile(label: str, value: str, detail: str = "", hero: bool = False, href: str = "") -> str:
    inner = (f"<div class=v>{value}</div><div class=l>{escape(label)}</div>"
             f"{f'<div class=d>{detail}</div>' if detail else ''}")
    body = f"<a href='{href}' style='color:inherit;text-decoration:none'>{inner}</a>" if href else inner
    return f"<div class='card tile{' hero' if hero else ''}'>{body}</div>"


def owner_ids() -> set[str]:
    from olx_watcher import load_dotenv
    load_dotenv(ROOT / ".env")
    return {c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()}


def access_pill(user, owners: set[str] | None = None) -> str:
    now = time.time()
    if owners and user["chat_id"] in owners:
        return "<span class='pill accent'>👑 владелец</span>"
    if user["blocked"]:
        return "<span class='pill bad'>🚫 заблокировал</span>"
    if user["paid_until"] <= now:
        return "<span class='pill'>⏳ истёк</span>"
    if user["plan"] == "paid":
        return f"<span class='pill good'>💰 до {dt(user['paid_until'], '%d.%m')}</span>"
    # plan='trial' и после бонусных дней (за друга, подарок): денег не было, но доступ есть.
    label = "пробный" if user["paid_until"] - user["joined_at"] <= 3 * 86400 + 60 else "бесплатно"
    return f"<span class='pill warn'>🎁 {label} до {dt(user['paid_until'], '%d.%m')}</span>"


def person_link(chat_id, name) -> str:
    """Ссылка на карточку пользователя; после «удалить мои данные» его уже нет."""
    if not chat_id:
        return "—"
    if chat_id == "deleted":
        return "<span class=muted>удалил данные</span>"
    return f"<a href='/users/{escape(chat_id, quote=True)}'>{escape(name or chat_id)}</a>"


def user_name(user) -> str:
    name = " ".join(filter(None, [user["first_name"], user["last_name"]])) or "—"
    tag = f" <span class=muted>@{escape(user['username'])}</span>" if user["username"] else ""
    return f"<a href='/users/{escape(user['chat_id'], quote=True)}'>{escape(name)}</a>{tag}"


def table(head: list[str], rows: list[str], empty: str = "Пусто") -> str:
    if not rows:
        return f"<div class=table-wrap><div class=empty>{escape(empty)}</div></div>"
    cells = "".join(f"<th{' class=num' if h.startswith('#') else ''}>{escape(h.lstrip('#'))}</th>" for h in head)
    return f"<div class=table-wrap><table><thead><tr>{cells}</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"


EVENT_LABELS = {
    "start": "👋 пришёл в бота", "watch_add": "➕ добавил поиск", "watch_delete": "🗑 удалил поиск",
    "watch_edit": "✏️ изменил поиск", "watch_pause": "⏸ поставил на паузу", "watch_resume": "▶️ возобновил",
    "filter": "🎯 сменил фильтр", "favorite_add": "⭐ в избранное", "receipt": "📸 прислал чек",
    "grant": "✅ доступ продлён", "expired": "⏳ доступ истёк", "stars_paid": "⭐ оплатил Stars",
    "referral_join": "🎁 пришёл друг", "referral_reward": "🎁 награда за друга", "broadcast": "📣 рассылка",
    "revoke": "⛔ доступ снят",
}


# --- Защита действий ------------------------------------------------------------
@app.before_request
def same_origin_posts():
    """POST — только со страниц самой панели: чужая вкладка не продлит доступ за вас."""
    if request.method == "POST":
        origin = request.headers.get("Origin") or request.headers.get("Referer") or ""
        if origin and request.host not in origin:
            abort(403)


def back(path: str, message: str):
    return redirect(f"{path}{'&' if '?' in path else '?'}ok={quote(message)}")


# --- 💼 Обзор -------------------------------------------------------------------
@app.get("/")
def overview():
    db = feed_db()
    con, s = db.c, db.stats()
    revenue = daily(con, "SELECT decided_at, amount_kzt FROM payments WHERE status='approved' AND decided_at>=?")
    signups = daily(con, "SELECT joined_at, 1 FROM users WHERE joined_at>=?")
    sent = daily(con, "SELECT sent_at, 1 FROM deliveries WHERE sent_at>=?")
    users = s["users"] or 0
    with_search = con.execute("SELECT COUNT(DISTINCT chat_id) FROM watches").fetchone()[0]
    stages = [("Пришли в бота", users), ("Добавили поиск", with_search), ("Платили хоть раз", s["ever_paid"]),
              ("Платят сейчас", s["paid"])]
    top = max(users, 1)
    funnel = "".join(
        f"<div class=row><span>{escape(name)}</span><div><div class=bar style='width:{max(value / top * 100, 0.5):.1f}%'></div></div>"
        f"<b class=num>{num(value)}</b></div>" for name, value in stages)
    conversion = f"{s['ever_paid'] / users * 100:.0f}% пришедших заплатили" if users else "пока нет пользователей"
    events = con.execute("SELECT e.*, u.first_name, u.username FROM events e LEFT JOIN users u USING(chat_id) "
                         "ORDER BY e.id DESC LIMIT 12").fetchall()
    event_items = "".join(
        f"<li><span>{EVENT_LABELS.get(e['kind'], escape(e['kind']))} · {person_link(e['chat_id'], e['first_name'] or e['username'])}</span>"
        f"<span class='muted small nowrap'>{ago(e['at'])}</span></li>" for e in events) or "<li class=muted>Пока пусто</li>"
    queries = popular_queries(con, 8)
    query_items = "".join(f"<li><a href='/searches?{urlencode({'q': q})}'>{escape(q)}</a><b>{n}</b></li>"
                          for q, n in queries) or "<li class=muted>Пока нет поисков</li>"
    pending = s["pending"]
    body = (
        f"<div class='grid g4'>"
        f"{tile('Выручка за 30 дней', money(s['revenue_30d']), f'всего {money(s["revenue_total"])}', hero=True)}"
        f"{tile('Платят сейчас', num(s['paid']), f'пробный доступ: {num(s["trial"])}', href='/users?f=paid')}"
        f"{tile('Пользователей', num(users), f'+{num(s["new_7d"])} за неделю, сегодня +{num(s["new_today"])}', href='/users')}"
        f"{tile('Чеки на проверке', num(pending), 'нужно подтвердить' if pending else 'всё обработано', href='/payments')}"
        f"</div><div class='grid g3' style='margin-top:12px'>"
        f"{chart('Выручка по дням', revenue, 'bar', 'money')}{chart('Новые пользователи', signups)}{chart('Отправлено объявлений', sent, 'line')}"
        f"</div><div class='grid g3' style='margin-top:12px'>"
        f"<div class='card funnel'><div class=chart-title><b>Воронка</b><span>{conversion}</span></div>{funnel}</div>"
        f"<div class=card><div class=chart-title><b>Популярные запросы</b><a class=small href='/searches'>все поиски →</a></div><ul class=list>{query_items}</ul></div>"
        f"<div class=card><div class=chart-title><b>Последние действия</b><a class=small href='/events'>журнал →</a></div><ul class=list>{event_items}</ul></div>"
        f"</div><div class='grid g4' style='margin-top:12px'>"
        f"{tile('Заходили за 7 дней', num(s['active_7d']))}{tile('Поисков', num(s['watches']), f'разных выдач в опросе: {num(s["urls"])}', href='/searches')}"
        f"{tile('Отправлено сегодня', num(s['sent_today']), f'за неделю: {num(s["sent_7d"])}', href='/deliveries')}"
        f"{tile('Заблокировали бота', num(s['blocked']))}</div>")
    con.close()
    return layout("Обзор", "/", body, "Платный бот: деньги, пользователи и как работает поиск. Время — Алматы.")


def popular_queries(con, limit: int) -> list[tuple[str, int]]:
    """Что ищут чаще всего: текст из «q-…» в ссылках поисков."""
    from olx_feed import parse_search
    counts: dict[str, int] = {}
    for (url,) in con.execute("SELECT search_url FROM watches"):
        query = parse_search(url)["query"] or "по ссылке (без запроса)"
        counts[query] = counts.get(query, 0) + 1
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]


# --- 👥 Пользователи ------------------------------------------------------------
USER_FILTERS = {"all": "Все", "paid": "💰 Платят", "trial": "🎁 Пробный", "expired": "⏳ Истёк", "blocked": "🚫 Заблокировали"}


@app.get("/users")
def users():
    db, owners = feed_db(), owner_ids()
    query, kind = request.args.get("q", "").strip(), request.args.get("f", "all")
    now = int(time.time())
    where = {"paid": "paid_until>? AND plan='paid'", "trial": "paid_until>? AND plan='trial'",
             "expired": "paid_until<=?", "blocked": "blocked=1 AND ?>0"}.get(kind, "?>0")
    params: list = [now]
    if query:
        where += " AND (chat_id LIKE ? OR username LIKE ? OR first_name LIKE ? OR last_name LIKE ?)"
        params += [f"%{query.lstrip('@')}%"] * 4
    rows = db.c.execute(
        "SELECT u.*, (SELECT COUNT(*) FROM watches w WHERE w.chat_id=u.chat_id) watches_n, "
        "(SELECT COUNT(*) FROM deliveries d WHERE d.chat_id=u.chat_id) sent_n, "
        "(SELECT COALESCE(SUM(amount_kzt),0) FROM payments p WHERE p.chat_id=u.chat_id AND p.status='approved') paid_sum "
        f"FROM users u WHERE {where} ORDER BY COALESCE(last_seen_at, joined_at) DESC LIMIT 500", params).fetchall()
    chips = "".join(f"<a href='/users?{urlencode({'f': k, 'q': query})}' class='{'on' if k == kind else ''}'>{v}</a>"
                    for k, v in USER_FILTERS.items())
    toolbar = (f"<div class=toolbar><form class=inline><input name=q value='{escape(query, quote=True)}' "
               f"placeholder='Имя, @username или ID' style='width:260px'><input type=hidden name=f value='{escape(kind, quote=True)}'>"
               f"<button>Найти</button></form><div class=chips>{chips}</div></div>")
    lines = [f"<tr><td>{user_name(r)}<div class='muted small'>ID {escape(r['chat_id'])}</div></td>"
             f"<td>{access_pill(r, owners)}</td><td class=num>{r['watches_n']}</td><td class=num>{num(r['sent_n'])}</td>"
             f"<td class=num>{money(r['paid_sum']) if r['paid_sum'] else '—'}</td>"
             f"<td class=nowrap>{dt(r['joined_at'], '%d.%m.%Y')}</td><td class=nowrap>{ago(r['last_seen_at'])}</td></tr>" for r in rows]
    db.c.close()
    return layout("Пользователи", "/users", toolbar + table(
        ["Пользователь", "Доступ", "#Поисков", "#Получил", "#Заплатил", "Пришёл", "Был"], lines, "Никого не нашлось"),
        f"Показано: {len(rows)}")


@app.get("/users/<chat_id>")
def user_card(chat_id: str):
    db, owners = feed_db(), owner_ids()
    user = db.user(chat_id)
    if not user:
        abort(404)
    invited, invited_paid = db.referral_stats(chat_id)
    referrer = db.user(user["referrer"]) if user["referrer"] else None
    watches = db.watches(chat_id)
    payments = db.payments_of(chat_id, 50)
    sent = db.recent_deliveries(chat_id, 20)
    events = db.c.execute("SELECT * FROM events WHERE chat_id=? ORDER BY id DESC LIMIT 25", (chat_id,)).fetchall()
    from olx_feed import settings
    from olx_watcher import load_config
    cfg = settings(load_config())
    grant_form = (f"<form class=inline method=post action='/users/{escape(chat_id, quote=True)}/grant'>"
                  f"<select name=preset><option value='{cfg['period_days']}:1'>💰 +{cfg['period_days']} дней — оплата {money(cfg['price_kzt'])}</option>"
                  f"<option value='3:0'>🎁 +3 дня бонус</option><option value='7:0'>🎁 +7 дней бонус</option>"
                  f"<option value='-1:0'>➖ минус 1 день</option><option value='revoke'>⛔ снять доступ сейчас</option></select>"
                  f"<button>Применить</button></form>")
    info = (f"<dl class=kv><dt>Доступ</dt><dd>{access_pill(user, owners)} <span class=muted>· {dt(user['paid_until'], '%d.%m.%Y %H:%M')}</span></dd>"
            f"<dt>Пришёл</dt><dd>{dt(user['joined_at'], '%d.%m.%Y %H:%M')}{f' · по приглашению {user_name(referrer)}' if referrer else ''}</dd>"
            f"<dt>Последний раз</dt><dd>{ago(user['last_seen_at'])}</dd>"
            f"<dt>Фильтр выгоды</dt><dd>{'все новые' if not user['min_discount'] else f'от {user["min_discount"]}% дешевле рынка'}</dd>"
            f"<dt>Пригласил</dt><dd>{invited} чел., оплатили {invited_paid}</dd>"
            f"<dt>Избранное</dt><dd>{db.count('favorites', chat_id)}</dd>"
            f"<dt>ID</dt><dd><code>{escape(chat_id)}</code></dd></dl>")
    watch_rows = [f"<tr><td><a href='{escape(w['search_url'], quote=True)}' target=_blank rel=noopener>{escape(w['title'])}</a>"
                  f"{f'<div class=small>🚫 {escape(w["exclude_words"])}</div>' if w['exclude_words'] else ''}</td>"
                  f"<td>{'<span class=pill>⏸ пауза</span>' if w['paused'] else '<span class=\"pill good\">● активен</span>'}</td>"
                  f"<td class=num>{w['sent_count']}</td><td class=nowrap>{ago(w['last_sent_at'])}</td></tr>" for w in watches]
    pay_rows = [f"<tr><td class=nowrap>{dt(p['created_at'])}</td><td>{escape(p['method'])}</td><td>{status_pill(p['status'])}</td>"
                f"<td class=num>{p['days']}</td><td class=num>{money(p['amount_kzt'])}</td></tr>" for p in payments]
    sent_rows = [f"<tr><td><a href='{escape(d['url'] or '', quote=True)}' target=_blank rel=noopener>{escape(d['title'] or '—')}</a></td>"
                 f"<td class=num>{money(d['price_kzt'])}</td><td>{discount_pill(d['discount_pct'])}</td><td class=nowrap>{ago(d['sent_at'])}</td></tr>" for d in sent]
    event_rows = [f"<li><span>{EVENT_LABELS.get(e['kind'], escape(e['kind']))}{with_detail(db, e)}</span>"
                  f"<span class='muted small nowrap'>{dt(e['at'])}</span></li>" for e in events]
    name = " ".join(filter(None, [user["first_name"], user["last_name"]])) or chat_id
    body = (f"<div class='grid g2'><div class=card>{info}</div>"
            f"<div class=card><div class=chart-title><b>Доступ</b><span>пользователь получит сообщение от бота</span></div>{grant_form}"
            f"<h2 style='margin-top:18px'>Журнал</h2><ul class=list>{''.join(event_rows) or '<li class=muted>Пусто</li>'}</ul></div></div>"
            f"<h2>Поиски · {len(watches)}</h2>{table(['Поиск', 'Статус', '#Прислано', 'Последнее'], watch_rows, 'Поисков нет')}"
            f"<h2>Оплаты</h2>{table(['Когда', 'Способ', 'Статус', '#Дней', '#Сумма'], pay_rows, 'Оплат не было')}"
            f"<h2>Последние присланные</h2>{table(['Объявление', '#Цена', 'Рынок', 'Когда'], sent_rows, 'Пока ничего')}")
    db.c.close()
    sub = f"@{escape(user['username'])}" if user["username"] else ""
    return layout(name, "/users", body, sub)


@app.post("/users/<chat_id>/grant")
def user_grant(chat_id: str):
    import olx_feed as feed
    from olx_watcher import load_config
    db = feed_db()
    cfg = feed.settings(load_config())
    preset = request.form.get("preset", "")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    owner_ids()  # подгружает .env
    token = os.environ.get("TELEGRAM_BOT_TOKEN", token)
    if preset == "revoke":
        db.set_user(chat_id, paid_until=int(time.time()), expiring_notified=1, expired_notified=0)
        db.log(chat_id, "revoke", "доступ снят в панели")
        db.c.close()
        return back(f"/users/{quote(chat_id)}", "Доступ снят — бот сообщит, что он закончился")
    days, _, paid = preset.partition(":")
    if not days.lstrip("-").isdigit():
        abort(400)
    days_n = int(days)
    amount = round(int(cfg["price_kzt"]) * days_n / int(cfg["period_days"])) if paid == "1" else 0
    user = db.grant(chat_id, days_n, by="dashboard", amount_kzt=amount)
    if not user:
        abort(404)
    if days_n > 0:
        feed.notify_granted(db, token, user)
    db.c.close()
    return back(f"/users/{quote(chat_id)}", f"Доступ до {dt(user['paid_until'], '%d.%m.%Y %H:%M')}")


def external(url: str, label: str) -> str:
    return f"<a href='{escape(url, quote=True)}' target=_blank rel=noopener>{escape(label)}</a>"


def event_detail(db, event) -> str:
    """Подробность события ссылкой, а не сырым ID или адресом.

    В журнал пишется то, что было под рукой: ссылка поиска, ID поиска, ID
    объявления, ID друга. Здесь это превращается в название, по которому
    можно кликнуть.
    """
    from olx_feed import watch_title
    detail = (event["detail"] or "").strip()
    kind, chat_id = event["kind"], event["chat_id"]
    if not detail:
        return ""
    if kind in {"referral_join", "referral_reward"}:
        friend = db.user(detail)
        return person_link(detail, (friend["first_name"] or friend["username"]) if friend else None)
    if kind in {"watch_add", "watch_edit"} and detail.startswith("http"):
        watch = db.c.execute("SELECT title FROM watches WHERE search_url=? AND chat_id=?", (detail, chat_id)).fetchone()
        return external(detail, watch["title"] if watch else watch_title(detail))
    if kind in {"watch_delete", "watch_pause", "watch_resume"} and detail.isdigit():
        watch = db.watch(int(detail))
        return external(watch["search_url"], watch["title"]) if watch else f"поиск #{escape(detail)} (удалён)"
    if kind == "favorite_add":
        ad = db.c.execute("SELECT title, url FROM deliveries WHERE ad_id=? AND url IS NOT NULL ORDER BY id DESC LIMIT 1",
                          (detail,)).fetchone()
        return external(ad["url"], ad["title"] or detail) if ad else escape(detail)
    if detail.startswith("http"):
        return external(detail, watch_title(detail) if "olx.kz" in detail else detail[:60])
    return escape(detail[:80])


def with_detail(db, event) -> str:
    detail = event_detail(db, event)
    return f" <span class=muted>· {detail}</span>" if detail else ""


def status_pill(status: str) -> str:
    return {"approved": "<span class='pill good'>✅ подтверждён</span>", "pending": "<span class='pill warn'>⏳ на проверке</span>",
            "rejected": "<span class='pill bad'>❌ отклонён</span>", "refunded": "<span class=pill>↩️ возврат</span>"}.get(
        status, f"<span class=pill>{escape(status)}</span>")


def discount_pill(pct) -> str:
    if pct is None:
        return "<span class='muted small'>—</span>"
    if pct >= 60:
        return f"<span class='pill warn'>⚠️ −{pct}%</span>"
    if pct >= 10:
        return f"<span class='pill good'>🔥 −{pct}%</span>"
    if pct <= -10:
        return f"<span class='pill bad'>+{-pct}%</span>"
    return "<span class=pill>≈ рынок</span>"


# --- 💳 Оплаты ------------------------------------------------------------------
@app.get("/payments")
def payments():
    db = feed_db()
    con = db.c
    pending = db.pending_payments()
    pend_rows = [f"<tr><td class=nowrap>#{p['id']} · {dt(p['created_at'])}</td>"
                 f"<td><a href='/users/{escape(p['chat_id'], quote=True)}'>{escape(p['first_name'] or p['username'] or p['chat_id'])}</a>"
                 f"{f' <span class=muted>@{escape(p["username"])}</span>' if p['username'] else ''}</td>"
                 f"<td class=muted>фото чека — в Telegram у бота</td>"
                 f"<td class=nowrap><form class=inline method=post action='/payments/{p['id']}/approve'><button>✅ Подтвердить</button></form> "
                 f"<form class=inline method=post action='/payments/{p['id']}/reject'><button class=danger>Отклонить</button></form></td></tr>"
                 for p in pending]
    method = request.args.get("m", "")
    where, params = ("WHERE p.method=?", [method]) if method else ("", [])
    history = con.execute(f"SELECT p.*, u.first_name, u.username FROM payments p LEFT JOIN users u USING(chat_id) "
                          f"{where} ORDER BY p.created_at DESC LIMIT 300", params).fetchall()
    by_method = con.execute("SELECT method, COUNT(*) n, COALESCE(SUM(amount_kzt),0) s FROM payments "
                            "WHERE status='approved' GROUP BY method ORDER BY s DESC").fetchall()
    names = {"receipt": "📸 Kaspi-чек", "stars": "⭐ Stars", "manual": "✋ вручную", "referral": "🎁 за друга"}
    tiles = "".join(tile(names.get(r["method"], r["method"]), money(r["s"]), f"{r['n']} шт.") for r in by_method)
    chips = "".join(f"<a href='/payments{('?m=' + k) if k else ''}' class='{'on' if k == method else ''}'>{v}</a>"
                    for k, v in [("", "Все"), *names.items()])
    hist_rows = [f"<tr><td class=nowrap>{dt(p['created_at'])}</td><td>"
                 f"{person_link(p['chat_id'], p['first_name'] or p['username'])}</td>"
                 f"<td>{names.get(p['method'], escape(p['method']))}</td><td>{status_pill(p['status'])}</td>"
                 f"<td class=num>{p['days']}</td><td class=num>{money(p['amount_kzt'])}</td></tr>" for p in history]
    revenue = daily(con, "SELECT decided_at, amount_kzt FROM payments WHERE status='approved' AND decided_at>=?", 60)
    body = (f"<h2 style='margin-top:0'>На проверке · {len(pending)}</h2>"
            f"{table(['Чек', 'Пользователь', '', ''], pend_rows, 'Нет чеков на проверке 👌')}"
            f"<div class='grid g4' style='margin-top:16px'>{tiles}</div>"
            f"<div style='margin-top:12px'>{chart('Выручка по дням', revenue, 'bar', 'money')}</div>"
            f"<h2>История</h2><div class=toolbar><div class=chips>{chips}</div></div>"
            f"{table(['Когда', 'Пользователь', 'Способ', 'Статус', '#Дней', '#Сумма'], hist_rows, 'Оплат пока не было')}")
    con.close()
    return layout("Оплаты", "/payments", body, "Kaspi-чеки подтверждаются здесь или кнопкой в Telegram — пользователь получит сообщение.")


@app.post("/payments/<int:payment_id>/<decision>")
def payment_decision(payment_id: int, decision: str):
    import olx_feed as feed
    from olx_watcher import load_config
    owner_ids()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    db = feed_db()
    cfg = feed.settings(load_config())
    payment = db.payment(payment_id)
    if not payment or payment["status"] != "pending":
        db.c.close()
        return back("/payments", "Этот чек уже обработан")
    if decision == "approve":
        user = db.grant(payment["chat_id"], int(cfg["period_days"]), by="dashboard",
                        amount_kzt=int(cfg["price_kzt"]), method="receipt", payment_id=payment_id)
        feed.notify_granted(db, token, user)
        message = f"Чек #{payment_id} подтверждён, доступ до {dt(user['paid_until'], '%d.%m.%Y')}"
    elif decision == "reject":
        db.reject_payment(payment_id, "dashboard")
        feed.safe_send(db, token, payment["chat_id"],
                       "❌ <b>Оплата не подтверждена.</b>\nПроверьте сумму и реквизиты и отправьте чек ещё раз.")
        message = f"Чек #{payment_id} отклонён"
    else:
        abort(404)
    db.c.close()
    return back("/payments", message)


# --- 🔎 Поиски ------------------------------------------------------------------
@app.get("/searches")
def searches():
    db = feed_db()
    con = db.c
    query = request.args.get("q", "").strip()
    where, params = ("WHERE w.title LIKE ? OR w.search_url LIKE ?", [f"%{query}%"] * 2) if query else ("", [])
    rows = con.execute(
        "SELECT w.*, u.first_name, u.username, u.chat_id uid, f.last_polled, f.baseline_done FROM watches w "
        "LEFT JOIN users u ON u.chat_id=w.chat_id LEFT JOIN feed_urls f ON f.search_url=w.search_url "
        f"{where} ORDER BY w.sent_count DESC, w.id DESC LIMIT 500", params).fetchall()
    lines = []
    for w in rows:
        median, samples = db.market(w["search_url"], 30)
        lines.append(
            f"<tr><td><a href='{escape(w['search_url'], quote=True)}' target=_blank rel=noopener>{escape(w['title'])}</a>"
            f"{f'<div class=small>🚫 {escape(w["exclude_words"])}</div>' if w['exclude_words'] else ''}</td>"
            f"<td><a href='/users/{escape(w['uid'] or '', quote=True)}'>{escape(w['first_name'] or w['username'] or w['chat_id'])}</a></td>"
            f"<td>{'<span class=pill>⏸ пауза</span>' if w['paused'] else '<span class=\"pill good\">● активен</span>'}</td>"
            f"<td class=num>{w['sent_count']}</td><td class=num>{money(median) if median and samples >= 8 else '<span class=muted>мало данных</span>'}"
            f"<div class='muted small'>{samples} объявл.</div></td><td class=nowrap>{ago(w['last_polled'])}</td></tr>")
    queries = popular_queries(con, 20)
    top = max((n for _, n in queries), default=1)
    query_bars = "".join(
        f"<div class=row><a href='/searches?{urlencode({'q': q})}' title='{escape(q, quote=True)}' style='overflow:hidden;text-overflow:ellipsis;white-space:nowrap'>{escape(q)}</a>"
        f"<div><div class=bar style='width:{n / top * 100:.1f}%'></div></div><b class=num>{n}</b></div>" for q, n in queries)
    body = (f"<div class='grid g2'><div class='card funnel'><div class=chart-title><b>Популярные запросы</b><span>сколько поисков</span></div>"
            f"{query_bars or '<div class=muted>Пока нет</div>'}</div>"
            f"<div class=card><div class=chart-title><b>Как это работает</b></div><p class=muted style=margin:0>Одинаковые ссылки разных людей "
            f"опрашиваются одним запросом. «Рынок» — медиана цен этой выдачи за 30 дней; с ней сравнивается каждое новое объявление. "
            f"«Опрошен» — когда бот последний раз читал эту выдачу.</p></div></div>"
            f"<h2>Все поиски · {len(rows)}</h2><div class=toolbar><form class=inline><input name=q value='{escape(query, quote=True)}' "
            f"placeholder='Запрос или часть ссылки' style='width:260px'><button>Найти</button></form></div>"
            f"{table(['Поиск', 'Чей', 'Статус', '#Прислано', '#Рынок', 'Опрошен'], lines, 'Поисков нет')}")
    con.close()
    return layout("Поиски", "/searches", body)


# --- 📨 Отправленное ------------------------------------------------------------
@app.get("/deliveries")
def deliveries():
    db = feed_db()
    con = db.c
    rows = con.execute("SELECT d.*, u.first_name, u.username, w.title watch_title FROM deliveries d "
                       "LEFT JOIN users u ON u.chat_id=d.chat_id LEFT JOIN watches w ON w.id=d.watch_id "
                       "ORDER BY d.sent_at DESC LIMIT 300").fetchall()
    lines = [f"<tr><td><a href='{escape(d['url'] or '', quote=True)}' target=_blank rel=noopener>{escape(d['title'] or '—')}</a>"
             f"<div class='muted small'>{escape(d['watch_title'] or 'поиск удалён')}</div></td>"
             f"<td><a href='/users/{escape(d['chat_id'], quote=True)}'>{escape(d['first_name'] or d['username'] or d['chat_id'])}</a></td>"
             f"<td class=num>{money(d['price_kzt'])}</td><td>{discount_pill(d['discount_pct'])}</td><td class=nowrap>{ago(d['sent_at'])}</td></tr>"
             for d in rows]
    sent = daily(con, "SELECT sent_at, 1 FROM deliveries WHERE sent_at>=?")
    con.close()
    return layout("Отправленное", "/deliveries", chart("Отправлено по дням", sent, "line") + "<h2>Последние 300</h2>" +
                  table(["Объявление", "Кому", "#Цена", "Рынок", "Когда"], lines, "Пока ничего не отправлено"))


# --- 🧾 Журнал ------------------------------------------------------------------
@app.get("/events")
def events():
    db = feed_db()
    con = db.c
    kind = request.args.get("k", "")
    where, params = ("WHERE e.kind=?", [kind]) if kind else ("", [])
    rows = con.execute(f"SELECT e.*, u.first_name, u.username FROM events e LEFT JOIN users u USING(chat_id) "
                       f"{where} ORDER BY e.id DESC LIMIT 400", params).fetchall()
    kinds = con.execute("SELECT kind, COUNT(*) n FROM events GROUP BY kind ORDER BY n DESC").fetchall()
    chips = (f"<a href='/events' class='{'on' if not kind else ''}'>Все</a>" +
             "".join(f"<a href='/events?k={quote(k['kind'])}' class='{'on' if k['kind'] == kind else ''}'>"
                     f"{EVENT_LABELS.get(k['kind'], escape(k['kind']))} · {k['n']}</a>" for k in kinds))
    lines = [f"<tr><td class=nowrap>{dt(e['at'], '%d.%m %H:%M:%S')}</td><td>{EVENT_LABELS.get(e['kind'], escape(e['kind']))}</td>"
             f"<td>{person_link(e['chat_id'], e['first_name'] or e['username'])}</td>"
             f"<td class=small style='max-width:420px'>{event_detail(db, e)}</td></tr>"
             for e in rows]
    con.close()
    return layout("Журнал", "/events", f"<div class=toolbar><div class=chips>{chips}</div></div>" +
                  table(["Когда", "Что", "Кто", "Подробности"], lines, "Журнал пуст"),
                  "Все действия пользователей и владельца — для разбора «почему так вышло».")


# --- 🎮 Личный режим: видеокарты --------------------------------------------------
COLUMNS = {
    "profile": ("profile_id", "Раздел"),
    "title": ("title", "Объявление"),
    # Сортируем по рангу поколения, а не по имени: строкой «GTX 1050» встало бы
    # раньше «GTX 960», хотя карта новее на четыре поколения.
    "model": ("model_rank", "Модель"),
    "price": ("price_kzt", "Цена"),
    "reason": ("reject_reason", "Причина отсева"),
    "status": ("status", "Статус"),
    "seller": ("seller_name", "Продавец"),
    "risk": ("risk_flags", "Риски"),
    "new": ("first_seen", "Появилось"),
}


def order_by(sort: str, direction: str) -> str:
    # Пустые значения всегда внизу при любом направлении.
    column = COLUMNS.get(sort, COLUMNS["price"])[0]
    way = "DESC" if direction == "desc" else "ASC"
    return f"{column} IS NULL, {column} {way}, first_seen DESC"


def sort_link(key: str, label: str, sort: str, direction: str) -> str:
    """Заголовок-ссылка: первый клик сортирует, повторный разворачивает."""
    active = key == sort
    nxt = "desc" if active and direction == "asc" else "asc"
    params = {k: v for k, v in request.args.items() if k not in ("sort", "dir")}
    params.update(sort=key, dir=nxt)
    arrow = (" ▲" if direction == "asc" else " ▼") if active else ""
    return f"<th><a href='{request.path}?{urlencode(params)}'>{escape(label)}{arrow}</a></th>"


def rows_table(rows, notes: dict[str, str], show_reason: bool, sort: str, direction: str) -> str:
    order = ["title", "model", "price", "reason" if show_reason else "status", "seller", "risk", "new"]
    head = "<tr>" + "".join(sort_link(key, COLUMNS[key][1], sort, direction) for key in order) + "</tr>"
    cells = []
    for r in rows:
        note = notes.get(r["ad_id"], "")
        price = money(r["price_kzt"]) if r["price_kzt"] is not None else "<span class=muted>не распознана</span>"
        if show_reason:
            status = f"<span class='pill bad'>{escape(r['reject_reason'])}</span>" if r["reject_reason"] else "<span class='pill good'>прошло</span>"
        else:
            status = (f"<form class=inline method=post action=/gpu/update>"
                      f"<input type=hidden name=id value='{escape(r['ad_id'], quote=True)}'>"
                      f"<select name=status>{''.join(f'<option{" selected" if r["status"] == s else " "}>{s}</option>' for s in ('new', 'interested', 'ignored'))}</select>"
                      f"<select name=deal>{''.join(f'<option{" selected" if r["deal_status"] == d else " "}>{d}</option>' for d in ('new', 'позвонить', 'написал', 'договорился', 'купил', 'архив'))}</select>"
                      f"<input name=note placeholder='заметка' style='width:120px'><button class=ghost>Сохранить</button></form>")
        flags = "".join(flag for flag, on in (("<div class=small>⛏ майнинг</div>", r["is_mining"]),
                                              ("<div class=small>🚫 снято с публикации</div>", r["is_gone"]),
                                              ("<div class='small muted'>не отправлено</div>", not r["telegram_message_id"])) if on)
        cells.append(
            f"<tr{' class=gone' if r['is_gone'] else ''}><td><a href='{escape(r['url'], quote=True)}' target=_blank rel=noopener>"
            f"{escape(r['title'] or '—')}</a>{f'<div class=small>📝 {escape(note)}</div>' if note else ''}</td>"
            f"<td class=nowrap>{escape(r['model'] or '—')}{flags}</td>"
            f"<td class='num'>{price}<div><a class=small href='/gpu/price/{escape(r['ad_id'], quote=True)}'>история</a></div></td>"
            f"<td>{status}</td><td>{escape(r['seller_name'] or '—')}</td><td class=small>{escape(r['risk_flags'] or '—')}</td>"
            f"<td class=nowrap>{ago(r['first_seen'])}</td></tr>")
    return f"<div class=table-wrap><table><thead>{head}</thead><tbody>{''.join(cells)}</tbody></table></div>"


def gpu_listing(title: str, active: str, where: str, params: list, show_reason: bool,
                default_sort: str = "price", before: str = "") -> str:
    query = request.args.get("q", "").strip()
    model_filter = request.args.get("model", "").strip()
    price_min = request.args.get("price_min", "").strip()
    price_max = request.args.get("price_max", "").strip()
    sort = request.args.get("sort", default_sort)
    direction = request.args.get("dir", "desc" if sort == "new" else "asc")
    clauses, values = [where] if where else [], list(params)
    if query:
        clauses.append("(title LIKE ? OR model LIKE ? OR seller_name LIKE ?)")
        values += [f"%{query}%"] * 3
    if model_filter:
        clauses.append("model = ?")
        values.append(model_filter)
    # Значения из адресной строки могут быть чем угодно: ?price_min=abc роняло
    # страницу на int() с 500-й ошибкой. Нечисловой фильтр просто игнорируем.
    for raw, sql in ((price_min, "price_kzt >= ?"), (price_max, "price_kzt <= ?")):
        if not raw:
            continue
        try:
            values.append(int(raw.replace(" ", "").replace(" ", "")))
        except ValueError:
            continue
        clauses.append(sql)
    clause = " WHERE " + " AND ".join(clauses) if clauses else ""
    con = connect()
    if not table_exists(con, "ads"):
        con.close()
        return layout(title, active, "<div class='card empty'>Режим видеокарт ещё не запускался.</div>")
    rows = con.execute(f"SELECT * FROM ads{clause} ORDER BY {order_by(sort, direction)} LIMIT 500", values).fetchall()
    notes = {r["ad_id"]: r["body"] for r in
             con.execute("SELECT ad_id,body FROM notes WHERE id IN (SELECT MAX(id) FROM notes GROUP BY ad_id)")}
    models = [r[0] for r in con.execute("SELECT DISTINCT model FROM ads WHERE model IS NOT NULL ORDER BY model_rank")]
    paused = con.execute("SELECT value FROM meta WHERE key='watcher_paused'").fetchone()
    last = con.execute("SELECT MAX(first_seen) FROM ads").fetchone()[0]
    con.close()
    options = "".join(f"<option value='{escape(m, quote=True)}'{' selected' if m == model_filter else ''}>{escape(m)}</option>" for m in models)
    toolbar = (f"<div class=toolbar><form class=inline><input name=q value='{escape(query, quote=True)}' placeholder='Название, модель, продавец'>"
               f"<select name=model><option value=''>Все модели</option>{options}</select>"
               f"<input name=price_min value='{escape(price_min, quote=True)}' placeholder='от ₸' style='width:90px'>"
               f"<input name=price_max value='{escape(price_max, quote=True)}' placeholder='до ₸' style='width:90px'>"
               f"<input type=hidden name=sort value='{escape(sort, quote=True)}'><input type=hidden name=dir value='{escape(direction, quote=True)}'>"
               f"<button>Показать</button></form></div>")
    state = ("<span class='pill warn'>⏸ на паузе — снять: /menu в Telegram</span>" if paused and paused[0] == "1"
             else "<span class='pill good'>● работает</span>")
    subtitle = f"Личный обход {state} · последнее объявление {ago(last)} · показано {len(rows)} · <a href='/gpu/settings'>настройки поиска</a>"
    return layout(title, active, before + toolbar + rows_table(rows, notes, show_reason, sort, direction), subtitle)


def reason_chips(groups) -> str:
    """Причины отсева, свёрнутые по категориям («устаревшая серия: …» — их десятки)."""
    categories: dict[str, list[tuple[str, int]]] = {}
    for row in groups:
        category = row["r"].split(":", 1)[0] if ":" in row["r"] else row["r"]
        categories.setdefault(category, []).append((row["r"], row["c"]))
    chips = [f"<a class=reason href='/gpu'><b>{sum(g['c'] for g in groups)}</b>все причины</a>"]
    for category, items in sorted(categories.items(), key=lambda kv: -sum(c for _, c in kv[1])):
        total = sum(count for _, count in items)
        if len(items) == 1 and items[0][0] == category:
            chips.append(f"<a class=reason href='/gpu?reason={quote(category)}'><b>{total}</b>{escape(category)}</a>")
            continue
        inner = "".join(f"<a href='/gpu?reason={quote(reason)}'>{escape(reason.split(': ', 1)[-1])} · {count}</a>" for reason, count in items)
        chips.append(f"<details class=reason><summary><b>{total}</b>{escape(category)} <span class=muted>· {len(items)}</span></summary>"
                     f"<div class=subs><a href='/gpu?group={quote(category)}'>показать все {total}</a>{inner}</div></details>")
    return f"<div class=reasons>{''.join(chips)}</div>"


@app.get("/gpu")
def gpu_rejected():
    """Что фильтры съели и почему — сгруппировано по причине."""
    reason, group = request.args.get("reason", ""), request.args.get("group", "")
    con = connect()
    groups = con.execute("SELECT reject_reason r, COUNT(*) c FROM ads WHERE reject_reason != '' "
                         "GROUP BY r ORDER BY c DESC").fetchall() if table_exists(con, "ads") else []
    con.close()
    if reason:
        where, params = "reject_reason = ?", [reason]
    elif group:
        where, params = "reject_reason LIKE ?", [f"{group}:%"]
    else:
        where, params = "reject_reason != ''", []
    return gpu_listing("Отсеянные", "/gpu", where, params, True, before=reason_chips(groups) if groups else "")


@app.get("/gpu/passed")
def gpu_passed():
    """Всё, что проходит фильтр сейчас, — включая не отправленное после смены правил."""
    return gpu_listing("Прошли фильтр", "/gpu/passed", "reject_reason = ''", [], False)


@app.get("/gpu/today")
def gpu_today():
    midnight = int(datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    return gpu_listing("Новые за сегодня", "/gpu/today", "first_seen >= ?", [midnight], True, "new")


@app.get("/gpu/mining")
def gpu_mining():
    """Карты без видеовыходов (P106/P104, CMP): формально NVIDIA, но смотреть отдельно."""
    return gpu_listing("Майнинговые карты", "/gpu/mining", "is_mining = 1", [], True)


@app.get("/gpu/all")
def gpu_all():
    return gpu_listing("Все объявления", "/gpu/all", "", [], True)


@app.post("/gpu/update")
def gpu_update():
    ad_id = request.form["id"]
    con = connect()
    con.execute("UPDATE ads SET status=?, deal_status=? WHERE ad_id=?",
                (request.form["status"], request.form["deal"], ad_id))
    note = request.form.get("note", "").strip()
    if note:
        con.execute("INSERT INTO notes(ad_id,created_at,body) VALUES(?,?,?)", (ad_id, int(time.time()), note))
    con.commit()
    con.close()
    return redirect(request.referrer or "/gpu/passed")


@app.get("/gpu/price/<ad_id>")
def gpu_price(ad_id: str):
    con = connect()
    rows = con.execute("SELECT recorded_at,price_kzt FROM price_history WHERE ad_id=? AND price_kzt IS NOT NULL "
                       "ORDER BY recorded_at", (ad_id,)).fetchall()
    ad = con.execute("SELECT title, url FROM ads WHERE ad_id=?", (ad_id,)).fetchone()
    con.close()
    if not rows:
        return layout("История цены", "", "<div class='card empty'>История цены пока отсутствует.</div>"), 404
    points = [(dt(r["recorded_at"], "%d.%m"), r["price_kzt"], dt(r["recorded_at"])) for r in rows]
    prices = [r["price_kzt"] for r in rows]
    body = (f"<div class='grid g3'>{tile('Сейчас', money(prices[-1]))}{tile('Минимум', money(min(prices)))}{tile('Максимум', money(max(prices)))}</div>"
            f"<div style='margin-top:12px'>{chart('Цена', points, 'line', 'money', f'{len(rows)} замеров')}</div>"
            + (f"<p><a href='{escape(ad['url'], quote=True)}' target=_blank rel=noopener>Открыть на OLX →</a></p>" if ad else ""))
    return layout((ad["title"] if ad else ad_id)[:80], "", body, "История цены")


@app.get("/gpu/market")
def gpu_market():
    """Обзор рынка: цены по моделям среди прошедших фильтр."""
    con = connect()
    models = con.execute(
        "SELECT model, COUNT(*) cnt, CAST(AVG(price_kzt) AS INTEGER) avg_price, MIN(price_kzt) min_price, "
        "MAX(price_kzt) max_price, MIN(model_rank) rnk FROM ads WHERE model IS NOT NULL AND price_kzt IS NOT NULL "
        "AND reject_reason = '' GROUP BY model ORDER BY rnk").fetchall() if table_exists(con, "ads") else []
    con.close()
    if not models:
        return layout("Рынок видеокарт", "/gpu/market", "<div class='card empty'>Пока нет данных.</div>")
    points = [(r["model"], r["avg_price"], f"{r['model']}: средняя, {r['cnt']} объявл.") for r in models]
    lines = [f"<tr><td>{escape(r['model'])}</td><td class=num>{r['cnt']}</td><td class=num>{money(r['min_price'])}</td>"
             f"<td class=num><b>{money(r['avg_price'])}</b></td><td class=num>{money(r['max_price'])}</td></tr>" for r in models]
    body = (chart("Средняя цена по моделям", points, "bar", "money", "по прошедшим фильтр") +
            "<h2>По моделям</h2>" + table(["Модель", "#Объявлений", "#Мин", "#Средняя", "#Макс"], lines))
    return layout("Рынок видеокарт", "/gpu/market", body, "Модели — по поколениям, от старых к новым.")


# --- 📊 Аналитика -----------------------------------------------------------------
ANALYTICS_CATEGORIES = [
    ("gpu", "Видеокарты"), ("cpu", "Процессоры"), ("mb", "Материнские платы"),
    ("ram", "Память"), ("storage", "Накопители"), ("psu", "Блоки питания"),
    ("case", "Корпуса"), ("monitor", "Мониторы"), ("cooling", "Охлаждение"),
]
ANALYTICS_PERIODS = {"7": 7, "30": 30, "90": 90, "365": 365, "all": None}


def _analytics_empty(title: str, active: str) -> str:
    return layout(title, active,
                  "<div class='card empty'>Аналитика пока не собрана: нет базы "
                  "<code>analytics.sqlite3</code> или в ней ещё нет объявлений.</div>")


@app.get("/analytics")
def analytics_overview():
    con = analytics_connect()
    if con is None or not table_exists(con, "ads"):
        if con:
            con.close()
        return _analytics_empty("Аналитика: рынок", "/analytics")

    cat = request.args.get("cat", "gpu")
    if cat not in dict(ANALYTICS_CATEGORIES):
        cat = "gpu"
    period_key = request.args.get("period", "30")
    if period_key not in ANALYTICS_PERIODS:
        period_key = "30"
    days = ANALYTICS_PERIODS[period_key]
    region = request.args.get("region", "").strip()
    query = request.args.get("q", "").strip()
    valid_regions = [r[0] for r in con.execute(
        "SELECT DISTINCT region FROM market_daily WHERE group_key=? AND region != '' ORDER BY region",
        (f"cat:{cat}",),
    ).fetchall()]
    if region not in valid_regions:
        region = ""

    def qs(**over):
        params = {"cat": cat, "period": period_key, "region": region, "q": query}
        params.update(over)
        return urlencode({k: v for k, v in params.items() if v not in ("", None)})
    now = time.time()
    day_ago = now - 86400

    active_n = con.execute(
        "SELECT COUNT(*) FROM ads WHERE decision='accepted' AND status='active'"
    ).fetchone()[0]
    new_24 = con.execute(
        "SELECT COUNT(*) FROM ads WHERE decision='accepted' AND first_seen>=?", (day_ago,)
    ).fetchone()[0]
    closed_24 = con.execute(
        "SELECT COUNT(*) FROM ads WHERE decision='accepted' AND closed_at>=?", (day_ago,)
    ).fetchone()[0]
    queue_n = con.execute(
        "SELECT COUNT(*) FROM review_queue WHERE status='open'"
    ).fetchone()[0] if table_exists(con, "review_queue") else 0
    archived_n = con.execute("SELECT COUNT(*) FROM archived_ids").fetchone()[0] \
        if table_exists(con, "archived_ids") else 0

    chips = "".join(
        f"<a href='/analytics?{qs(cat=c)}' "
        f"class='{'on' if c == cat else ''}'>{escape(name)}</a>"
        for c, name in ANALYTICS_CATEGORIES)
    period_chips = "".join(
        f"<a href='/analytics?{qs(period=p)}' "
        f"class='{'on' if p == period_key else ''}'>"
        f"{'Всё время' if p == 'all' else p + ' дн.'}</a>"
        for p in ANALYTICS_PERIODS)
    region_chips = (
        f"<a href='/analytics?{qs(region='')}' class='{'on' if not region else ''}'>Весь Казахстан</a>"
        + "".join(
            f"<a href='/analytics?{qs(region=r)}' class='{'on' if r == region else ''}'>{escape(r)}</a>"
            for r in valid_regions))

    # Дневные агрегаты выбранной категории (market_daily хранится в Live постоянно)
    series_sql = ("SELECT day, median_price, active_n FROM market_daily "
                  "WHERE group_key=? AND region=?")
    series_params: list = [f"cat:{cat}", region]
    if days:
        series_sql += " AND day>=date('now', ?)"
        series_params.append(f"-{days} days")
    series_sql += " ORDER BY day"
    series = con.execute(series_sql, series_params).fetchall()
    median_points = [(r["day"][5:], r["median_price"]) for r in series if r["median_price"]]
    active_points = [(r["day"][5:], r["active_n"]) for r in series]

    latest_day = con.execute("SELECT MAX(day) FROM market_daily").fetchone()[0]
    group_rows = con.execute(
        """
        SELECT a.group_key,
               COUNT(*) cnt,
               CAST(AVG(a.price) AS INTEGER) avg_price,
               (SELECT md.median_price FROM market_daily md
                WHERE md.group_key = a.group_key AND md.region = '' AND md.day = ?
                ORDER BY md.day DESC LIMIT 1) median_price
        FROM ads a
        WHERE a.decision='accepted' AND a.status='active' AND a.group_key LIKE ?
          AND (? = '' OR a.region = ?)
          AND (? = '' OR a.group_key LIKE ?)
        GROUP BY a.group_key
        ORDER BY cnt DESC LIMIT 30
        """,
        (latest_day, f"{cat}/%", region, region, query, f"%{query}%"),
    ).fetchall() if latest_day else []

    region_rows = con.execute(
        """
        SELECT region, active_n, median_price FROM market_daily
        WHERE group_key=? AND region != '' AND day=?
        ORDER BY active_n DESC LIMIT 20
        """,
        (f"cat:{cat}", latest_day),
    ).fetchall() if latest_day else []

    con.close()

    group_lines = "".join(
        f"<tr><td><a href='/analytics/group?{urlencode({'key': r['group_key']})}'>"
        f"{escape(r['group_key'])}</a></td><td class=num>{r['cnt']}</td>"
        f"<td class=num>{money(r['median_price'])}</td><td class=num>{money(r['avg_price'])}</td></tr>"
        for r in group_rows) or "<tr><td colspan=4 class=muted>Пока пусто</td></tr>"
    region_lines = "".join(
        f"<tr><td>{escape(r['region'])}</td><td class=num>{r['active_n']}</td>"
        f"<td class=num>{money(r['median_price'])}</td></tr>"
        for r in region_rows) or "<tr><td colspan=3 class=muted>Пока пусто</td></tr>"

    body = (
        f"<div class='grid g4'>"
        f"{tile('Активных в аналитике', num(active_n), f'в архиве: {num(archived_n)}', hero=True, href='/analytics/ads?type=active')}"
        f"{tile('Новых за 24 ч', num(new_24), href='/analytics/ads?type=new')}"
        f"{tile('Снято за 24 ч', num(closed_24), href='/analytics/ads?type=closed')}"
        f"{tile('Очередь проверки', num(queue_n), 'разобрать →' if queue_n else '', href='/analytics/queue')}"
        f"</div>"
        f"<div class=toolbar style='margin-top:14px'><div class='chips'>{chips}</div></div>"
        f"<div class=toolbar><div class='chips'>{period_chips}</div></div>"
        f"<div class=toolbar><div class='chips'>{region_chips}</div></div>"
        f"<div class=toolbar><form class=inline method=get action='/analytics'>"
        f"<input type=hidden name=cat value='{escape(cat, quote=True)}'>"
        f"<input type=hidden name=period value='{escape(period_key, quote=True)}'>"
        f"<input type=hidden name=region value='{escape(region, quote=True)}'>"
        f"<input name=q value='{escape(query, quote=True)}' placeholder='группа: rtx3060…' style='width:240px'>"
        f"<button>Найти группу</button></form></div>"
        f"<div class='grid g2' style='margin-top:12px'>"
        f"{chart('Медианная цена, ₸', median_points, 'line', 'money', dict(ANALYTICS_CATEGORIES)[cat])}"
        f"{chart('Активных объявлений', active_points, 'line', '', dict(ANALYTICS_CATEGORIES)[cat])}"
        f"</div>"
        f"<h2>Группы: {escape(dict(ANALYTICS_CATEGORIES)[cat])}</h2>"
        f"<div class=table-wrap><table><thead><tr><th>Группа</th><th class=num>Активных</th>"
        f"<th class=num>Медиана</th><th class=num>Средняя</th></tr></thead><tbody>{group_lines}</tbody></table></div>"
        f"<h2>Регионы</h2>"
        f"<div class=table-wrap><table><thead><tr><th>Регион</th><th class=num>Активных</th>"
        f"<th class=num>Медиана</th></tr></thead><tbody>{region_lines}</tbody></table></div>"
    )
    return layout("Аналитика: рынок", "/analytics", body,
                  "Дневные агрегаты хранятся в боевой базе постоянно; карточки старше "
                  "45 дней после снятия уезжают в архив. Время — Алматы.")


@app.get("/analytics/group")
def analytics_group():
    key = request.args.get("key", "").strip()
    con = analytics_connect()
    if con is None or not table_exists(con, "ads") or not key:
        if con:
            con.close()
        return _analytics_empty("Аналитика: группа", "/analytics")
    rows = con.execute(
        """
        SELECT ad_id, title, price, city, region, status, url, first_seen
        FROM ads WHERE group_key=? ORDER BY first_seen DESC LIMIT 30
        """,
        (key,),
    ).fetchall()
    series = con.execute(
        "SELECT day, median_price, active_n, views_delta FROM market_daily "
        "WHERE group_key=? AND region='' ORDER BY day",
        (key,),
    ).fetchall()
    con.close()
    def _ad_title(r) -> str:
        text = escape((r["title"] or "")[:60])
        if r["url"]:
            return f"<a href='{escape(r['url'], quote=True)}' target=_blank rel=noopener>{text}</a>"
        return text

    lines = "".join(
        f"<tr><td>{_ad_title(r)}</td>"
        f"<td class=num>{money(r['price'])}</td><td>{escape(r['city'] or r['region'] or '—')}</td>"
        f"<td>{escape(r['status'] or '')}</td><td class=nowrap>{dt(r['first_seen'])}</td></tr>"
        for r in rows) or "<tr><td colspan=5 class=muted>Пока пусто</td></tr>"
    median_points = [(r["day"][5:], r["median_price"]) for r in series if r["median_price"]]
    active_points = [(r["day"][5:], r["active_n"]) for r in series]
    body = (
        f"<p><a href='/analytics'>← Рынок</a></p>"
        f"<div class='grid g2'>"
        f"{chart('Медианная цена, ₸', median_points, 'line', 'money', key)}"
        f"{chart('Активных объявлений', active_points, 'line', '', key)}"
        f"</div><h2>Последние объявления: {escape(key)}</h2>"
        f"<div class=table-wrap><table><thead><tr><th>Объявление</th><th class=num>Цена</th>"
        f"<th>Город</th><th>Статус</th><th>Появилось</th></tr></thead><tbody>{lines}</tbody></table></div>"
    )
    return layout(f"Группа: {key[:40]}", "/analytics", body, "Цены и активность по дням из market_daily.")


@app.get("/analytics/queue")
def analytics_queue():
    con = analytics_connect()
    if con is None or not table_exists(con, "review_queue"):
        if con:
            con.close()
        return _analytics_empty("Аналитика: очередь проверки", "/analytics/queue")
    rows = con.execute(
        """
        SELECT q.ad_id, q.source, q.reason, a.title, a.price, a.currency,
               a.city, a.group_key, a.decision, a.confidence_raw, a.url
        FROM review_queue q JOIN ads a ON a.ad_id = q.ad_id
        WHERE q.status='open' ORDER BY q.priority ASC, q.created_at ASC LIMIT 100
        """
    ).fetchall() if not request.args.get("source") else con.execute(
        """
        SELECT q.ad_id, q.source, q.reason, a.title, a.price, a.currency,
               a.city, a.group_key, a.decision, a.confidence_raw, a.url
        FROM review_queue q JOIN ads a ON a.ad_id = q.ad_id
        WHERE q.status='open' AND q.source=? ORDER BY q.priority ASC, q.created_at ASC LIMIT 100
        """,
        (request.args.get("source"),),
    ).fetchall()
    con.close()
    if not rows:
        body = "<div class='card empty'>Очередь пуста — все спорные и аудит разобраны.</div>"
        return layout("Аналитика: очередь проверки", "/analytics/queue", body)
    cards = []
    for r in rows:
        price = f"{r['price']:,} {r['currency'] or ''}".replace(",", " ") if r["price"] is not None else "—"
        title = escape((r["title"] or "")[:80])
        if r["url"]:
            title = f"<a href='{escape(r['url'], quote=True)}' target=_blank rel=noopener>{title}</a>"
        conf = f"{r['confidence_raw']:.2f}" if r["confidence_raw"] is not None else "—"
        cards.append(
            f"<div class='card' style='margin-bottom:10px'>"
            f"<b>{title}</b> <span class='pill warn'>{escape(r['source'])}</span> "
            f"<span class='pill'>{escape(r['reason'])}</span> "
            f"<span class='pill accent'>{escape(r['group_key'] or 'без группы')}</span> "
            f"<span class=muted>{escape(price)} · {escape(r['city'] or '')} · уверенность {conf}</span>"
            f"<form class=inline method=post style='margin-top:8px' "
            f"action='/analytics/queue/{escape(r['ad_id'])}/accept'>"
            f"<input name=group value='{escape(r['group_key'] or '', quote=True)}' placeholder='группа' style='width:220px'>"
            f"<input name=comment placeholder='комментарий' style='width:220px'>"
            f"<button>✅ В аналитику</button></form> "
            f"<form class=inline method=post action='/analytics/queue/{escape(r['ad_id'])}/reject'>"
            f"<input name=comment placeholder='причина' style='width:220px'>"
            f"<select name=tag><option value=''>тег причины…</option>"
            f"<option>не тот товар</option><option>комплект</option><option>запчасти</option>"
            f"<option>цена-приманка</option><option>дубль</option><option>другое</option></select>"
            f"<button class=danger>❌ Не в аналитику</button></form> "
            f"<form class=inline method=post action='/analytics/queue/{escape(r['ad_id'])}/skip'>"
            f"<button class=ghost>Пропустить</button></form></div>"
        )
    return layout("Аналитика: очередь проверки", "/analytics/queue", "".join(cards),
                  "Спорные объявления, пограничные аномалии цены и случайный аудит 1–2%.")


@app.post("/analytics/queue/<ad_id>/accept")
def analytics_queue_accept(ad_id: str):
    from analytics.review import resolve
    from analytics.store import Store
    group = (request.form.get("group") or "").strip() or None
    comment = (request.form.get("comment") or "").strip() or None
    with Store(analytics_path()) as store:
        resolve(store, ad_id, "accepted", group_key=group, comment=comment, by="dashboard")
    return back("/analytics/queue", "Объявление принято в аналитику")


@app.post("/analytics/queue/<ad_id>/reject")
def analytics_queue_reject(ad_id: str):
    from analytics.review import resolve
    from analytics.store import Store
    comment = (request.form.get("comment") or "").strip() or None
    tag = (request.form.get("tag") or "").strip()
    with Store(analytics_path()) as store:
        resolve(store, ad_id, "rejected", tags=[tag] if tag else (), comment=comment, by="dashboard")
    return back("/analytics/queue", "Объявление отклонено")


@app.post("/analytics/queue/<ad_id>/skip")
def analytics_queue_skip(ad_id: str):
    from analytics.review import skip as review_skip
    from analytics.store import Store
    with Store(analytics_path()) as store:
        review_skip(store, ad_id)
    return back("/analytics/queue", "Пропущено")


@app.get("/analytics/quality")
def analytics_quality():
    con = analytics_connect()
    if con is None or not table_exists(con, "ads"):
        if con:
            con.close()
        return _analytics_empty("Аналитика: качество данных", "/analytics/quality")
    from analytics.aggregate import audit_metrics
    from analytics.quality import scan_summary
    metrics = audit_metrics(con)
    suspicious = scan_summary(con)
    by_decision = con.execute(
        "SELECT decision, COUNT(*) c FROM ads GROUP BY decision ORDER BY c DESC"
    ).fetchall()
    outliers_n = con.execute("SELECT COUNT(*) FROM ads WHERE price_outlier=1").fetchone()[0]
    excluded_n = con.execute("SELECT COUNT(*) FROM ads WHERE in_stats=0").fetchone()[0]
    con.close()
    prec = metrics["precision_accepted"]
    false_rej = metrics["false_rejected_rate"]
    prec_text = f"{prec * 100:.0f}%" if prec is not None else "—"
    false_text = f"{false_rej * 100:.0f}%" if false_rej is not None else "—"
    tiles = (
        f"<div class='grid g4'>"
        f"{tile('Точность accepted (аудит)', prec_text, 'проверено: ' + num(metrics['audit_accepted_total']), hero=True, href='/analytics/queue?source=audit')}"
        f"{tile('Ложные rejected', false_text, 'проверено: ' + num(metrics['audit_rejected_total']), href='/analytics/queue?source=audit')}"
        f"{tile('Открыто в очереди', num(metrics['open_total']), 'disputed: ' + num(metrics['open_disputed']) + ', аудит: ' + num(metrics['open_audit']), href='/analytics/queue')}"
        f"{tile('Меток всего', num(metrics['labels_total']), 'разобрано disputed: ' + num(metrics['disputed_resolved']), href='/analytics/labels')}"
        f"</div>"
        f"<div class='grid g3' style='margin-top:12px'>"
        f"{tile('Выбросов цены', num(outliers_n), 'в базе, но не в статистике', href='/analytics/excluded?reason=outlier')}"
        f"{tile('Исключено из статистики', num(excluded_n), 'договорная, обмен, non-KZT, выбросы', href='/analytics/excluded')}"
        f"{tile('Разобрано disputed', num(metrics['disputed_resolved']), href='/analytics/queue?source=disputed')}"
        f"</div>"
        f"<div class='grid g3' style='margin-top:12px'>"
        f"{tile('Подозрительных (патруль)', num(suspicious['suspicious_total']), 'детали ниже', href='/analytics/ads?pattern=brand_mismatch')}"
        f"{tile('Несовпадение бренда', num(suspicious['brand_mismatch']), href='/analytics/ads?pattern=brand_mismatch')}"
        f"{tile('Неявные модели GPU', num(suspicious['implicit_gpu']), href='/analytics/ads?pattern=implicit_gpu')}"
        f"{tile('Лоты без разбора', num(suspicious['lot_unparsed']), href='/analytics/ads?pattern=lot_unparsed')}"
        f"{tile('Группы /other в статистике', num(suspicious['other_in_stats']), href='/analytics/ads?pattern=other_in_stats')}"
        f"</div>"
    )
    lines = "".join(
        f"<tr><td>{escape(r['decision'] or 'без решения')}</td><td class=num>{r['c']}</td></tr>"
        for r in by_decision)
    body = tiles + "<h2>Объявления по решениям классификатора</h2>" + table(
        ["Решение", "#Объявлений"], lines.splitlines() or [lines], "Пока пусто")
    return layout("Аналитика: качество данных", "/analytics/quality", body,
                  "Аудит 1–2% accepted/rejected: точность принятых и доля ложных отказов.")


EXCLUDED_REASON_SQL = """
CASE
  WHEN intent = 'exchange' THEN 'exchange'
  WHEN currency IS NOT NULL AND currency != 'KZT' THEN 'foreign'
  WHEN price IS NULL THEN 'unknown_price'
  WHEN price <= 0 THEN 'free'
  WHEN price <= 1000 THEN 'symbolic'
  WHEN price_kind = 'budget' THEN 'budget'
  WHEN price_outlier = 1 THEN 'outlier'
  WHEN price_kind = 'negotiable' THEN 'negotiable'
  WHEN decision IS NULL OR decision != 'accepted' THEN 'not_accepted'
  ELSE 'other'
END
"""

EXCLUDED_REASON_LABELS = {
    "budget": "Договорная цена",
    "negotiable": "Торг (цена договорная)",
    "exchange": "Обмен",
    "foreign": "Валюта не KZT",
    "free": "Бесплатно / 0",
    "symbolic": "Символическая цена",
    "outlier": "Выброс MAD",
    "unknown_price": "Нет цены",
    "not_accepted": "Не принято классификатором",
    "other": "Прочее",
}


def _safe_next(default: str = "/analytics/excluded") -> str:
    nxt = request.form.get("next") or request.args.get("next") or default
    return nxt if nxt.startswith("/analytics") else default


def _ad_action_forms(ad_id: str, group_key: str, next_path: str) -> str:
    quoted = quote(ad_id, safe="")
    return (
        f"<form class=inline method=post action='/analytics/ads/{quoted}/include'>"
        f"<input type=hidden name=next value='{escape(next_path, quote=True)}'>"
        f"<input name=group value='{escape(group_key or '', quote=True)}' placeholder='группа' style='width:170px'>"
        f"<button>✅ В статистику</button></form> "
        f"<form class=inline method=post action='/analytics/ads/{quoted}/exclude'>"
        f"<input type=hidden name=next value='{escape(next_path, quote=True)}'>"
        f"<button class=danger>❌ Исключить</button></form>"
    )


def _ads_table(rows, next_path: str, *, show_reason: bool = False) -> str:
    lines = []
    for r in rows:
        title = escape((r["title"] or "")[:70])
        if r["url"]:
            title = f"<a href='{escape(r['url'], quote=True)}' target=_blank rel=noopener>{title}</a>"
        reason_cell = ""
        if show_reason:
            label = EXCLUDED_REASON_LABELS.get(r["reason"] or "", r["reason"] or "—")
            reason_cell = f"<td><span class='pill warn'>{escape(label)}</span></td>"
        lines.append(
            f"<tr><td>{title}<div class=muted small>{escape(r['ad_id'])}</div></td>"
            f"<td class=num>{money(r['price'])}</td>"
            f"<td>{escape(r['group_key'] or '—')}<div class=muted small>{escape(r['decision'] or '')} · {escape(r['price_kind'] or '')} {escape(r['currency'] or '')}</div></td>"
            f"<td>{escape(r['city'] or r['region'] or '—')}</td>"
            f"{reason_cell}"
            f"<td>{_ad_action_forms(r['ad_id'], r['group_key'] or '', next_path)}</td></tr>"
        )
    head_reason = "<th>Причина</th>" if show_reason else ""
    return (
        "<div class=table-wrap><table><thead><tr><th>Объявление</th><th class=num>Цена</th>"
        f"<th>Группа</th><th>Город</th>{head_reason}<th>Действие</th></tr></thead>"
        f"<tbody>{''.join(lines) or '<tr><td colspan=6 class=muted>Пока пусто</td></tr>'}</tbody></table></div>"
    )


@app.get("/analytics/ads")
def analytics_ads():
    con = analytics_connect()
    if con is None or not table_exists(con, "ads"):
        if con:
            con.close()
        return _analytics_empty("Аналитика: объявления", "/analytics")
    kind = request.args.get("type", "active")
    pattern = request.args.get("pattern", "").strip()
    now = time.time()
    if pattern:
        from analytics.quality import scan
        ids = scan(_ShimConn(con)).get(pattern, {}).get("ids", [])
        title = f"Объявления: {pattern}"
        subtitle = f"Патруль качества нашёл {len(ids)} объявлений по этому паттерну."
        rows = []
    elif kind == "new":
        title, subtitle = "Новые за 24 часа", "Появились в аналитике за последние сутки."
        ids = None
        rows = con.execute(
            "SELECT * FROM ads WHERE first_seen>=? ORDER BY first_seen DESC LIMIT 100", (now - 86400,)
        ).fetchall()
    elif kind == "closed":
        title, subtitle = "Снятые за 24 часа", "Закрылись за последние сутки (exit_kind — причина снятия)."
        ids = None
        rows = con.execute(
            "SELECT * FROM ads WHERE closed_at>=? ORDER BY closed_at DESC LIMIT 100", (now - 86400,)
        ).fetchall()
    else:
        title, subtitle = "Активные в статистике", "Приняты классификатором и участвуют в агрегатах."
        ids = None
        rows = con.execute(
            "SELECT * FROM ads WHERE decision='accepted' AND status='active' ORDER BY last_seen DESC LIMIT 100"
        ).fetchall()
    if pattern:
        rows = []
        for ad_id in ids[:100]:
            row = con.execute("SELECT * FROM ads WHERE ad_id=?", (ad_id,)).fetchone()
            if row:
                rows.append(row)
    next_path = request.full_path.rstrip("?")
    body = f"<p><a href='/analytics'>← Рынок</a></p>" + _ads_table(rows, next_path)
    con.close()
    return layout(title, "/analytics", body, subtitle)


class _ShimConn:
    def __init__(self, connection):
        self.connection = connection


@app.get("/analytics/excluded")
def analytics_excluded():
    con = analytics_connect()
    if con is None or not table_exists(con, "ads"):
        if con:
            con.close()
        return _analytics_empty("Аналитика: исключено из статистики", "/analytics/excluded")
    reason = request.args.get("reason", "").strip()
    cat = request.args.get("cat", "").strip()
    query = request.args.get("q", "").strip()
    try:
        page = max(1, int(request.args.get("page", "1")))
    except ValueError:
        page = 1
    per_page = 50

    counts = {
        r["reason"]: r["c"]
        for r in con.execute(
            f"SELECT {EXCLUDED_REASON_SQL} AS reason, COUNT(*) c FROM ads WHERE in_stats=0 GROUP BY reason"
        ).fetchall()
    }
    chips = "".join(
        f"<a href='/analytics/excluded?{urlencode({'reason': key, 'cat': cat, 'q': query})}' "
        f"class='{'on' if key == reason else ''}'>{escape(label)} · {counts.get(key, 0)}</a>"
        for key, label in EXCLUDED_REASON_LABELS.items()
    )
    all_chip = f"<a href='/analytics/excluded?{urlencode({'cat': cat, 'q': query})}' class='{'on' if not reason else ''}'>Все · {sum(counts.values())}</a>"

    where = "in_stats=0"
    params: list = []
    if reason in EXCLUDED_REASON_LABELS:
        where += f" AND ({EXCLUDED_REASON_SQL}) = ?"
        params.append(reason)
    if cat:
        where += " AND group_key LIKE ?"
        params.append(f"{cat}/%")
    if query:
        where += " AND title LIKE ?"
        params.append(f"%{query}%")
    rows = con.execute(
        f"SELECT *, {EXCLUDED_REASON_SQL} AS reason FROM ads WHERE {where} "
        "ORDER BY last_seen DESC LIMIT ? OFFSET ?",
        (*params, per_page, (page - 1) * per_page),
    ).fetchall()
    total_pages_query = con.execute(
        f"SELECT COUNT(*) FROM ads WHERE {where}", params
    ).fetchone()[0]
    total_pages = max(1, (total_pages_query + per_page - 1) // per_page)
    con.close()

    pager = ""
    if total_pages > 1:
        prev_link = f"<a href='/analytics/excluded?{urlencode({'reason': reason, 'cat': cat, 'q': query, 'page': page - 1})}'>← Назад</a>" if page > 1 else ""
        next_link = f"<a href='/analytics/excluded?{urlencode({'reason': reason, 'cat': cat, 'q': query, 'page': page + 1})}'>Вперёд →</a>" if page < total_pages else ""
        pager = f"<p>{prev_link} Страница {page} из {total_pages} {next_link}</p>"

    toolbar = (
        f"<div class=toolbar><div class='chips'>{all_chip}{chips}</div></div>"
        f"<div class=toolbar><form class=inline method=get action='/analytics/excluded'>"
        f"<input type=hidden name=reason value='{escape(reason, quote=True)}'>"
        f"<input name=cat value='{escape(cat, quote=True)}' placeholder='категория: gpu' style='width:130px'>"
        f"<input name=q value='{escape(query, quote=True)}' placeholder='поиск по заголовку…' style='width:220px'>"
        f"<button>Найти</button></form></div>"
    )
    next_path = request.full_path.rstrip("?")
    body = toolbar + _ads_table(rows, next_path, show_reason=True) + pager
    return layout("Аналитика: исключено из статистики", "/analytics/excluded", body,
                  "Договорная цена, обмен, non-KZT, выбросы MAD и непринятые классификатором. "
                  "Хранятся в таблице ads (in_stats=0); включение здесь фиксируется ручным override "
                  "и не слетит при следующем пересчёте выбросов.")


@app.post("/analytics/ads/<path:ad_id>/include")
def analytics_ad_include(ad_id: str):
    from analytics.review import resolve
    from analytics.store import Store
    group = (request.form.get("group") or "").strip() or None
    with Store(analytics_path()) as store:
        resolve(store, ad_id, "accepted", group_key=group, by="dashboard")
        store.connection.execute(
            "UPDATE ads SET stats_override=1, in_stats=1 WHERE ad_id=?", (ad_id,)
        )
        store.connection.commit()
    return back(_safe_next(), "Объявление включено в статистику")


@app.post("/analytics/ads/<path:ad_id>/exclude")
def analytics_ad_exclude(ad_id: str):
    from analytics.review import resolve
    from analytics.store import Store
    with Store(analytics_path()) as store:
        resolve(store, ad_id, "rejected", by="dashboard")
        store.connection.execute(
            "UPDATE ads SET stats_override=0, in_stats=0 WHERE ad_id=?", (ad_id,)
        )
        store.connection.commit()
    return back(_safe_next(), "Объявление исключено из статистики")


@app.get("/analytics/labels")
def analytics_labels():
    con = analytics_connect()
    if con is None or not table_exists(con, "labels"):
        if con:
            con.close()
        return _analytics_empty("Аналитика: метки админа", "/analytics/quality")
    rows = con.execute(
        """
        SELECT l.*, a.title FROM labels l LEFT JOIN ads a ON a.ad_id = l.ad_id
        ORDER BY l.created_at DESC LIMIT 100
        """
    ).fetchall()
    con.close()
    lines = "".join(
        f"<tr><td>{escape((r['title'] or '')[:60])}<div class=muted small>{escape(r['ad_id'])}</div></td>"
        f"<td>{escape(r['decision'])}</td><td>{escape(r['group_key'] or '—')}</td>"
        f"<td>{escape(r['source'])}</td><td>{escape(r['comment'] or '')}</td>"
        f"<td class=nowrap>{dt(r['created_at'])}</td></tr>" for r in rows
    ) or "<tr><td colspan=6 class=muted>Меток пока нет</td></tr>"
    body = (
        "<div class=table-wrap><table><thead><tr><th>Объявление</th><th>Решение</th>"
        "<th>Группа</th><th>Источник</th><th>Комментарий</th><th>Когда</th></tr></thead>"
        f"<tbody>{lines}</tbody></table></div>"
    )
    return layout("Аналитика: метки админа", "/analytics/quality", body,
                  "Решения владельца и аудита — материал для калибровки порогов и обучения модели.")


SETTINGS_FIELDS = [
    # key, подпись, min, max, шаг/тип
    ("collect_interval_seconds", "Интервал потока новинок, сек.", 60, 3600, "int"),
    ("views_every_hours", "Снимать просмотры каждые, часов", 0.5, 24, "float"),
    ("refresh_per_run", "Обновлять давних карточек за проход", 0, 50, "int"),
    ("new_max_pages", "Страниц новинок за проход", 1, 10, "int"),
    ("new_max_details_per_run", "Новых карточек за проход", 10, 1000, "int"),
    ("views_max_per_run", "Просмотров снимать за проход", 100, 20000, "int"),
]


@app.get("/analytics/settings")
def analytics_settings():
    from analytics import config as analytics_config
    cfg = analytics_config.load()
    meta: dict[str, str] = {}
    con = analytics_connect()
    if con is not None:
        try:
            meta = {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM meta")}
        except Exception:
            meta = {}
        con.close()
    defaults = {
        "collect_interval_seconds": str(cfg.collector.new_every_seconds),
        "views_every_hours": str(cfg.pageviews.every_hours),
        "refresh_per_run": str(cfg.collector.refresh_per_run),
        "new_max_pages": str(cfg.collector.max_pages),
        "new_max_details_per_run": str(cfg.collector.max_details_per_run),
        "views_max_per_run": str(cfg.collector.views_max_per_run),
    }
    rows = ""
    for key, label, lo, hi, kind in SETTINGS_FIELDS:
        current = meta.get(key, defaults[key])
        step = "0.5" if kind == "float" else "1"
        rows += (
            f"<tr><td>{escape(label)}<div class=muted small>по умолчанию: {escape(defaults[key])}</div></td>"
            f"<td><input type=number name='{key}' value='{escape(current, quote=True)}' "
            f"min='{lo}' max='{hi}' step='{step}' style='width:140px'></td></tr>"
        )
    try:
        import yaml
        main_cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")) or {}
    except Exception:
        main_cfg = {}
    bot_poll = main_cfg.get("poll_interval_seconds", "—")
    feed_poll = ((main_cfg.get("feed") or {}).get("poll_seconds") or "—")
    body = (
        f"<div class=card><h2>⚙ Настройки сбора аналитики</h2>"
        f"<p class=muted>Тонкая настройка без правки конфига и без перезапуска: "
        f"значения хранятся в базе аналитики и применяются со следующего цикла сборщика "
        f"(каждые {escape(defaults['collect_interval_seconds'])} сек. по умолчанию).</p>"
        f"<form method=post action='/analytics/settings'>"
        f"<div class=table-wrap><table><thead><tr><th>Настройка</th><th>Значение</th></tr></thead>"
        f"<tbody>{rows}</tbody></table></div>"
        f"<p><button>Сохранить настройки</button></p></form></div>"
        f"<div class=card><h2>Как обновляется поиск объявлений</h2>"
        f"<ul>"
        f"<li><b>Аналитика (поток новинок):</b> каждые {escape(meta.get('collect_interval_seconds', defaults['collect_interval_seconds']))} сек. листает выдачу «сначала новые» по всем 9 категориям, останавливается после 25 известных подряд (обычно 1–3 страницы), качает карточки новых через API.</li>"
        f"<li><b>Обновление давних:</b> {escape(meta.get('refresh_per_run', defaults['refresh_per_run']))} самых давних активных карточек за проход — ловит смену цены и снятие.</li>"
        f"<li><b>Просмотры OLX:</b> каждые {escape(meta.get('views_every_hours', defaults['views_every_hours']))} ч. батчами по 50.</li>"
        f"<li><b>Инвентаризация:</b> раз в сутки в 03:00 обходит все регионы срезами до потолка OLX в 1000 объявлений — так в аналитику попадают все активные, а не только новые.</li>"
        f"<li><b>Боевой бот:</b> полный обход выдачи каждые {escape(str(bot_poll))} сек. (config.yaml, только вручную через Git); лента подписчиков — каждые {escape(str(feed_poll))} сек.</li>"
        f"</ul></div>"
    )
    return layout("Аналитика: настройки сбора", "/analytics/settings", body,
                  "Интервалы и объёмы сбора без перезапуска сервиса.")


@app.post("/analytics/settings")
def analytics_settings_save():
    from analytics.db import set_meta
    from analytics.store import Store
    values: dict[str, str] = {}
    for key, _label, lo, hi, kind in SETTINGS_FIELDS:
        raw = (request.form.get(key) or "").strip()
        if not raw:
            continue
        try:
            value = float(raw)
        except ValueError:
            abort(400)
        if kind == "int":
            value = int(value)
        if not (lo <= value <= hi):
            abort(400)
        values[key] = str(value)
    if not values:
        abort(400)
    with Store(analytics_path()) as store:
        for key, value in values.items():
            set_meta(store.connection, key, value)
        store.connection.commit()
    return back("/analytics/settings", "Настройки сбора сохранены")


# --- ⚙️ Настройки личного поиска -------------------------------------------------
PERSONAL_KEYWORD_FIELDS = [
    ("required_any_keywords", "Обязательные слова (заголовок и описание)",
     "Хотя бы одно слово должно встречаться в тексте. Если список пуст — подходят все объявления в выдаче по цене."),
    ("model_number_keywords", "Номера моделей (только заголовок)",
     "Например: 3060, 4070 — ловит объявления без слова NVIDIA/GeForce."),
    ("excluded_any_keywords", "Исключить комплектующие / аксессуары (только заголовок)",
     "Например: кулер, вентилятор, чехол, кабель, запчасти."),
    ("hard_excluded_keywords", "Жёсткие стоп-слова (заголовок и описание)",
     "Исключает объявление при совпадении в любом месте: ноутбук, нерабочая, на запчасти."),
    ("foreign_vendor_keywords", "Чужие вендоры (только заголовок)",
     "Например: radeon, rx, amd — отсекает чужие марки, кроме сборных лотов."),
    ("outdated_keywords", "Устаревшие модели (только заголовок)",
     "Названия старых моделей, которые не ловятся правилом серий."),
    ("mining_keywords", "Майнинговые метки ⛏ (только заголовок)",
     "Не отсекает объявления, а помечает их значком ⛏ и кладёт в раздел «Майнинговые»."),
    ("risk_keywords", "Слова риска ⚠️ (заголовок и описание)",
     "Не отсекает объявления, а добавляет предупреждение о рисках (артефакт, ремонт…)."),
]


def _personal_base_config() -> dict:
    from olx_watcher import load_config
    try:
        return load_config() or {}
    except SystemExit:
        return {}


def _personal_storage():
    from olx_watcher import Storage
    return Storage(DB)


def _load_meta_json(storage, key: str, expected_type: type):
    raw = storage.setting(key, "")
    if not raw:
        return expected_type()
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, expected_type) else expected_type()
    except ValueError:
        return expected_type()


def _save_meta_json(storage, key: str, value) -> None:
    storage.set_setting(key, json.dumps(value, ensure_ascii=False))


def _parse_words_field(raw: str) -> list[str]:
    import re
    seen: set[str] = set()
    out: list[str] = []
    for part in re.split(r"[\n,]+", raw or ""):
        word = part.strip()
        if word and word.casefold() not in seen:
            seen.add(word.casefold())
            out.append(word)
    return out


def _parse_urls_field(raw: str) -> list[str]:
    out: list[str] = []
    for line in (raw or "").splitlines():
        url = line.strip()
        if url.startswith(("http://", "https://")) and url not in out:
            out.append(url)
    return out


def _parse_models_field(raw: str) -> list[dict]:
    import re
    models: list[dict] = []
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in re.split(r"[|;]", line)]
        if len(parts) < 3:
            parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3 or not parts[0]:
            continue
        try:
            exc = int(re.sub(r"\D", "", parts[1]))
            norm = int(re.sub(r"\D", "", parts[2]))
        except ValueError:
            continue
        models.append({"name": parts[0], "excellent_max": exc, "normal_max": norm})
    return models


def _format_models_field(models: list[dict]) -> str:
    return "\n".join(
        f"{m.get('name', '')} | {m.get('excellent_max', 0)} | {m.get('normal_max', 0)}"
        for m in (models or []) if m.get("name")
    )


def _slugify_profile(name: str) -> str:
    import re
    table_tr = str.maketrans({
        "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
        "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
        "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
        "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "",
        "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    })
    slug = name.lower().translate(table_tr)
    slug = re.sub(r"[^a-z0-9_-]+", "-", slug).strip("-_")
    return slug[:32] or f"p{int(time.time())}"


def _render_personal_settings(selected_profile: str = "", sandbox_result: str = "",
                              sandbox_values: dict | None = None) -> str:
    import olx_feed
    import olx_watcher

    base_cfg = _personal_base_config()
    storage = _personal_storage()
    try:
        eff = olx_watcher.effective_config(base_cfg, storage)
        paused = storage.setting("watcher_paused", "0") == "1"
        last_cycle = _load_meta_json(storage, "personal_last_cycle", dict)
        custom_profiles = _load_meta_json(storage, "personal_profiles", list)
        custom_ids = {p.get("id") for p in custom_profiles if isinstance(p, dict)}
        base_ids = {p.get("id") for p in (base_cfg.get("profiles") or []) if isinstance(p, dict)}
        counts = {"total": 0, "passed": 0, "fav": 0}
        if table_exists(storage.connection, "ads"):
            counts["total"] = storage.connection.execute("SELECT COUNT(*) FROM ads").fetchone()[0]
            counts["passed"] = storage.connection.execute(
                "SELECT COUNT(*) FROM ads WHERE reject_reason = ''").fetchone()[0]
            counts["fav"] = storage.connection.execute(
                "SELECT COUNT(*) FROM ads WHERE status = 'interested'").fetchone()[0]
    finally:
        storage.close()

    profiles = eff.get("profiles") or [{"id": "gpu", "name": "Видеокарты", "enabled": True}]
    by_id = {p["id"]: p for p in profiles}
    pid = selected_profile if selected_profile in by_id else profiles[0]["id"]
    active_profile = by_id[pid]
    merged_profile = olx_watcher.merge_profile(eff, active_profile)

    poll_sec = int(eff.get("poll_interval_seconds", 3600))
    poll_human = f"{poll_sec // 3600} ч {(poll_sec % 3600) // 60} мин" if poll_sec >= 3600 else f"{poll_sec // 60} мин"
    max_price = int(eff.get("max_price_kzt", 50000))
    max_pages = int(eff.get("max_pages_per_search", 0))
    page_delay = float(eff.get("page_delay_seconds", 1.5))
    max_cand = int(eff.get("max_candidates_per_search", 60))
    missing_lim = int(eff.get("missing_cycles_before_gone", 3))
    summary_time = str(eff.get("daily_summary_time", "21:00"))
    notify_first = bool(eff.get("notify_existing_on_first_run", False))

    last_info = (f"{ago(last_cycle['at'])}" if last_cycle.get("at") else "ещё не было")
    last_detail = (
        f"просмотрено {last_cycle.get('scanned', 0)}, новых {last_cycle.get('new', 0)}, "
        f"подходит {last_cycle.get('matched', 0)}, {last_cycle.get('duration', 0)} с"
        if last_cycle.get("at") else "данные появятся после завершения цикла"
    )
    enabled_count = sum(1 for p in profiles if p.get("enabled", True))
    passed_detail = f"из {num(counts['total'])} · избранное: {num(counts['fav'])}"
    tiles = (
        f"<div class='grid g4'>"
        f"{tile('Статус обхода', '⏸ На паузе' if paused else '● Работает', f'профилей активно: {enabled_count} из {len(profiles)}', hero=not paused)}"
        f"{tile('Частота и потолок', poll_human, f'общий потолок: {money(max_price)}')}"
        f"{tile('Последний прогон', last_info, last_detail)}"
        f"{tile('В личной базе', num(counts['passed']), passed_detail, href='/gpu/passed')}"
        f"</div>"
    )

    actions_bar = (
        f"<div class=toolbar style='margin-top:12px'>"
        f"<form class=inline method=post action='/gpu/settings/toggle-pause'>"
        f"<button class='{'ghost' if not paused else ''}'>{'▶ Возобновить обход' if paused else '⏸ Поставить на паузу'}</button></form>"
        f"<form class=inline method=post action='/gpu/settings/run-now'>"
        f"<button>⚡ Запустить обход сейчас</button></form>"
        f"<form class=inline method=post action='/gpu/settings/backfill'>"
        f"<button class=ghost>🔄 Пересчитать сохранённую базу</button></form>"
        f"</div>"
    )

    preset_btns = "".join(
        f"<button type=button class=ghost onclick=\"setPoll({sec})\">{escape(lbl)}</button>"
        for lbl, sec in [("2 мин", 120), ("5 мин", 300), ("15 мин", 900),
                         ("30 мин", 1800), ("1 ч", 3600), ("2 ч", 7200), ("6 ч", 21600)]
    )
    schedule_card = (
        f"<div class=card style='margin-top:12px'>"
        f"<div class=chart-title><b>⏱ Частота обновлений, обход и расписание</b>"
        f"<span>изменения применяются без перезапуска</span></div>"
        f"<form method=post action='/gpu/settings/schedule'>"
        f"<div class='grid g3'>"
        f"<div class=field><label>Частота обновлений, сек. (мин. 60)</label>"
        f"<input id=poll_sec type=number name=poll_interval_seconds value='{poll_sec}' min=60 max=86400 step=1>"
        f"<div class=presets>{preset_btns}</div></div>"
        f"<div class=field><label>Общий потолок цены, ₸ (синхронно с /setprice)</label>"
        f"<input type=number name=max_price_kzt value='{max_price}' min=0 max=100000000 step=500></div>"
        f"<div class=field><label>Время ежедневной сводки в Telegram</label>"
        f"<input type=time name=daily_summary_time value='{escape(summary_time, quote=True)}'></div>"
        f"<div class=field><label>Страниц на ссылку (0 = все до пустой)</label>"
        f"<input type=number name=max_pages_per_search value='{max_pages}' min=0 max=100 step=1></div>"
        f"<div class=field><label>Пауза между страницами, сек. (мин. 0.5)</label>"
        f"<input type=number name=page_delay_seconds value='{page_delay}' min=0.5 max=30 step=0.5></div>"
        f"<div class=field><label>Карточек со страницы / пропусков до «снято»</label>"
        f"<div style='display:flex;gap:8px'>"
        f"<input type=number name=max_candidates_per_search value='{max_cand}' min=1 max=200 title='Карточек со страницы' style='width:50%'>"
        f"<input type=number name=missing_cycles_before_gone value='{missing_lim}' min=1 max=50 title='Пропусков до снятия' style='width:50%'>"
        f"</div></div>"
        f"</div>"
        f"<label style='display:inline-flex;align-items:center;gap:8px;margin:6px 0 12px'>"
        f"<input type=checkbox name=notify_existing_on_first_run value=1{' checked' if notify_first else ''}>"
        f"При добавлении новой ссылки сразу присылать уже опубликованные подходящие объявления</label>"
        f"<div class=toolbar><button>💾 Сохранить расписание</button></div>"
        f"</form>"
        f"<form class=inline method=post action='/gpu/settings/schedule/reset'>"
        f"<button class=ghost>↩️ Сбросить расписание к config.yaml</button></form>"
        f"</div>"
        f"<script>function setPoll(s){{var el=document.getElementById('poll_sec');if(el)el.value=s;}}</script>"
    )

    profile_chips = []
    for p in profiles:
        is_on = bool(p.get("enabled", True))
        cls = "on" if p["id"] == pid else ""
        mark = "✅" if is_on else "⬜"
        profile_chips.append(
            f"<div style='display:inline-flex;align-items:center;gap:4px;margin:0 6px 6px 0'>"
            f"<a href='/gpu/settings?{urlencode({'profile': p['id']})}' class='{cls}'>{mark} {escape(p.get('name') or p['id'])}</a>"
            f"<form class=inline method=post action='/gpu/settings/profile/toggle'>"
            f"<input type=hidden name=profile_id value='{escape(p['id'], quote=True)}'>"
            f"<button class=ghost style='padding:4px 8px;font-size:12px' title='Включить / выключить'>"
            f"{'Выкл' if is_on else 'Вкл'}</button></form></div>"
        )

    city_opts = "".join(
        f"<option value='{escape(code, quote=True)}'{(' selected' if code == 'alma-ata' else '')}>{escape(label)}</option>"
        for code, label in olx_feed.CITIES.items()
    )

    new_profile_box = (
        f"<details style='margin:8px 0 14px'><summary class='btn ghost' style='display:inline-block'>➕ Создать новый профиль поиска</summary>"
        f"<form method=post action='/gpu/settings/profile/create' style='margin-top:10px;padding:12px;border:1px solid var(--line);border-radius:10px'>"
        f"<div class='grid g3'>"
        f"<div class=field><label>Название (например: Ноутбуки, Процессоры)</label>"
        f"<input name=name required placeholder='Ноутбуки'></div>"
        f"<div class=field><label>ID латиницей (необязательно)</label>"
        f"<input name=id placeholder='laptops'></div>"
        f"<div class=field><label>Потолок цены, ₸ (пусто = общий)</label>"
        f"<input type=number name=max_price_kzt min=0 step=500 placeholder='{max_price}'></div>"
        f"</div>"
        f"<div class='grid g2'>"
        f"<div class=field><label>Обязательные слова (через запятую или с новой строки)</label>"
        f"<textarea name=required_any_keywords rows=2 placeholder='rtx, gtx'></textarea></div>"
        f"<div class=field><label>Исключить слова из заголовка</label>"
        f"<textarea name=excluded_any_keywords rows=2 placeholder='чехол, сумка, на запчасти'></textarea></div>"
        f"</div>"
        f"<div class=field><label>Ссылки OLX (необязательно, по одной в строке)</label>"
        f"<textarea name=search_urls rows=2 placeholder='https://www.olx.kz/...'></textarea></div>"
        f"<button>Создать профиль</button></form></details>"
    )

    p_urls = "\n".join(merged_profile.get("search_urls") or [])
    p_price = active_profile.get("max_price_kzt", "")
    p_enabled = bool(active_profile.get("enabled", True))
    p_gpu_series = bool(merged_profile.get("gpu_series_filter", pid == "gpu"))
    p_models = _format_models_field(merged_profile.get("models") or [])
    models_count = len(merged_profile.get("models") or [])

    kw_inputs = []
    for key, label, hint in PERSONAL_KEYWORD_FIELDS:
        val = "\n".join(str(w) for w in (merged_profile.get(key) or []))
        kw_inputs.append(
            f"<div class=field><label>{escape(label)}</label>"
            f"<textarea name='{key}' rows=4>{escape(val)}</textarea>"
            f"<div class='muted small'>{escape(hint)}</div></div>"
        )

    is_custom_only = pid in custom_ids and pid not in base_ids
    url_builder = (
        f"<div style='margin:10px 0 14px;padding:12px;border:1px dashed var(--line);border-radius:10px;background:var(--surface-2)'>"
        f"<div class='small' style='font-weight:600;margin-bottom:6px'>🔗 Конструктор ссылки OLX (добавит в профиль «{escape(active_profile.get('name') or pid)}»)</div>"
        f"<form class=inline method=post action='/gpu/settings/profile/add-url'>"
        f"<input type=hidden name=profile_id value='{escape(pid, quote=True)}'>"
        f"<input name=query placeholder='Запрос (напр. rtx 3060 или iphone 15)' style='width:240px'>"
        f"<select name=city>{city_opts}</select>"
        f"<input type=number name=price_from placeholder='от ₸' style='width:95px'>"
        f"<input type=number name=price_to placeholder='до ₸' style='width:95px'>"
        f"<button class=ghost>➕ Собрать и добавить ссылку</button></form></div>"
    )

    profile_card = (
        f"<div class=card style='margin-top:12px'>"
        f"<div class=chart-title><b>🎯 Что ищем — профили и фильтры</b>"
        f"<span>выбрано: <code>{escape(pid)}</code></span></div>"
        f"<div class=toolbar><div class='chips' style='display:flex;flex-wrap:wrap'>{''.join(profile_chips)}</div></div>"
        f"{new_profile_box}"
        f"{url_builder}"
        f"<form method=post action='/gpu/settings/profile/save'>"
        f"<input type=hidden name=profile_id value='{escape(pid, quote=True)}'>"
        f"<div class='grid g3'>"
        f"<div class=field><label>Название профиля</label>"
        f"<input name=name value='{escape(str(active_profile.get('name') or pid), quote=True)}' required></div>"
        f"<div class=field><label>Потолок цены для профиля, ₸ (пусто = общий {money(max_price)})</label>"
        f"<input type=number name=max_price_kzt value='{escape(str(p_price), quote=True)}' min=0 max=100000000 step=500 placeholder='общий ({max_price})'></div>"
        f"<div class=field style='justify-content:flex-end'>"
        f"<label style='display:flex;align-items:center;gap:8px'><input type=checkbox name=enabled value=1{' checked' if p_enabled else ''}>Профиль включён в обход</label>"
        f"<label style='display:flex;align-items:center;gap:8px;margin-top:4px'><input type=checkbox name=gpu_series_filter value=1{' checked' if p_gpu_series else ''}>Правило серий GPU (NVIDIA/AMD/Intel)</label>"
        f"</div></div>"
        f"<div class=field><label>Ссылки выдачи OLX (по одной в строке)</label>"
        f"<textarea name=search_urls rows=3 placeholder='https://www.olx.kz/...'>{escape(p_urls)}</textarea>"
        f"<div class='muted small'>Для новых ссылок первый прогон соберёт базу без спама (если не включена галочка выше).</div></div>"
        f"<div class='grid g2'>{''.join(kw_inputs)}</div>"
        f"<details style='margin:8px 0 14px'><summary style='cursor:pointer;font-weight:600'>💰 Ценовые ориентиры моделей ({models_count} шт. — для подписей 🔥 Выгодно / ✅ Норма)</summary>"
        f"<div class=field style='margin-top:8px'>"
        f"<textarea name=models rows=8 placeholder='RTX 3060 | 104000 | 130000'>{escape(p_models)}</textarea>"
        f"<div class='muted small'>Формат строки: <code>Название | выгодно до | нормально до</code></div></div></details>"
        f"<div class=toolbar><button>💾 Сохранить профиль «{escape(active_profile.get('name') or pid)}»</button></div>"
        f"</form>"
        f"<div class=toolbar>"
        f"<form class=inline method=post action='/gpu/settings/profile/reset'>"
        f"<input type=hidden name=profile_id value='{escape(pid, quote=True)}'>"
        f"<button class=ghost>↩️ Сбросить профиль к config.yaml</button></form>"
        + (f"<form class=inline method=post action='/gpu/settings/profile/delete'>"
           f"<input type=hidden name=profile_id value='{escape(pid, quote=True)}'>"
           f"<button class=danger>🗑 Удалить профиль</button></form>" if is_custom_only else "")
        + f"</div></div>"
    )

    sv = sandbox_values or {}
    sb_title = str(sv.get("title", ""))
    sb_price = str(sv.get("price", ""))
    sb_desc = str(sv.get("description", ""))
    sb_opts = "".join(
        f"<option value='{escape(p['id'], quote=True)}'{' selected' if p['id'] == pid else ''}>{escape(p.get('name') or p['id'])}</option>"
        for p in profiles
    )
    sandbox_box = f"<div style='margin-top:12px'>{sandbox_result}</div>" if sandbox_result else ""
    sandbox_card = (
        f"<div class=card style='margin-top:12px'>"
        f"<div class=chart-title><b>🧪 Песочница: проверка фильтра на объявлении</b>"
        f"<span>проверяет текущие сохранённые правила без запросов к OLX</span></div>"
        f"<form method=post action='/gpu/settings/test'>"
        f"<div class='grid g3'>"
        f"<div class=field><label>Профиль</label><select name=profile_id>{sb_opts}</select></div>"
        f"<div class=field><label>Заголовок объявления</label><input name=title value='{escape(sb_title, quote=True)}' placeholder='Видеокарта Palit GTX 1660 Ti 6GB'></div>"
        f"<div class=field><label>Цена, ₸</label><input type=number name=price value='{escape(sb_price, quote=True)}' placeholder='45000'></div>"
        f"</div>"
        f"<div class=field><label>Описание</label><textarea name=description rows=2 placeholder='Не майнилась, пломбы на месте...'>{escape(sb_desc)}</textarea></div>"
        f"<button class=ghost>🧪 Проверить</button></form>"
        f"{sandbox_box}"
        f"</div>"
    )

    return layout(
        "Настройки личного поиска",
        "/gpu/settings",
        tiles + actions_bar + schedule_card + profile_card + sandbox_card,
        "Управление частотой обхода, ценами, ссылками и фильтрами отбора без правки config.yaml и перезапуска.",
    )


@app.get("/gpu/settings")
def gpu_settings():
    return _render_personal_settings(request.args.get("profile", ""))


@app.post("/gpu/settings/toggle-pause")
def gpu_settings_toggle_pause():
    storage = _personal_storage()
    try:
        paused = storage.setting("watcher_paused", "0") != "1"
        storage.set_setting("watcher_paused", "1" if paused else "0")
    finally:
        storage.close()
    return back("/gpu/settings", "Мониторинг поставлен на паузу" if paused else "Мониторинг возобновлён")


@app.post("/gpu/settings/run-now")
def gpu_settings_run_now():
    storage = _personal_storage()
    try:
        storage.set_setting("watcher_paused", "0")
        storage.set_setting("personal_run_now", "1")
    finally:
        storage.close()
    return back("/gpu/settings", "Запрос на внеочередной обход отправлен (начнётся в течение ~5 сек.)")


@app.post("/gpu/settings/backfill")
def gpu_settings_backfill():
    import olx_watcher
    storage = _personal_storage()
    try:
        stats = olx_watcher.recompute_ads(storage, _personal_base_config())
    finally:
        storage.close()
    return back(
        "/gpu/settings",
        f"База пересчитана: {stats['total']} объявлений, обновлено причин {stats['updated']}, проходят фильтр {stats['passed']}",
    )


@app.post("/gpu/settings/schedule")
def gpu_settings_schedule():
    import re
    storage = _personal_storage()
    try:
        cur = _load_meta_json(storage, "personal_settings", dict)
        try:
            poll = max(60, min(86400, int((request.form.get("poll_interval_seconds") or "").strip())))
            max_price = max(0, int((request.form.get("max_price_kzt") or "").strip()))
            max_pages = max(0, min(100, int((request.form.get("max_pages_per_search") or "").strip())))
            page_delay = max(0.5, min(30.0, float((request.form.get("page_delay_seconds") or "").strip())))
            max_cand = max(1, min(200, int((request.form.get("max_candidates_per_search") or "").strip())))
            missing_lim = max(1, min(50, int((request.form.get("missing_cycles_before_gone") or "").strip())))
        except ValueError:
            abort(400)
        summary_time = (request.form.get("daily_summary_time") or "21:00").strip()
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", summary_time):
            abort(400)
        cur.update({
            "poll_interval_seconds": poll,
            "max_price_kzt": max_price,
            "max_pages_per_search": max_pages,
            "page_delay_seconds": page_delay,
            "max_candidates_per_search": max_cand,
            "missing_cycles_before_gone": missing_lim,
            "daily_summary_time": summary_time,
            "notify_existing_on_first_run": request.form.get("notify_existing_on_first_run") == "1",
        })
        _save_meta_json(storage, "personal_settings", cur)
        # Сбрасываем старый /setprice-оверрайд, чтобы заданный в панели потолок вступил в силу.
        storage.set_setting("override_max_price", "")
    finally:
        storage.close()
    return back("/gpu/settings", "Расписание и общие настройки сохранены")


@app.post("/gpu/settings/schedule/reset")
def gpu_settings_schedule_reset():
    storage = _personal_storage()
    try:
        cur = _load_meta_json(storage, "personal_settings", dict)
        for key in ("poll_interval_seconds", "max_price_kzt", "max_pages_per_search",
                    "page_delay_seconds", "max_candidates_per_search",
                    "missing_cycles_before_gone", "daily_summary_time",
                    "notify_existing_on_first_run"):
            cur.pop(key, None)
        _save_meta_json(storage, "personal_settings", cur)
        storage.set_setting("override_max_price", "")
    finally:
        storage.close()
    return back("/gpu/settings", "Настройки расписания сброшены к config.yaml")


@app.post("/gpu/settings/profile/toggle")
def gpu_settings_profile_toggle():
    import olx_watcher
    pid = (request.form.get("profile_id") or "").strip()
    if not pid:
        abort(400)
    base_cfg = _personal_base_config()
    storage = _personal_storage()
    try:
        profiles = {p["id"]: p for p in olx_watcher.effective_config(base_cfg, storage).get("profiles", [])}
        if pid not in profiles:
            abort(404)
        new_state = not bool(profiles[pid].get("enabled", True))
        storage.set_setting(f"profile_enabled:{pid}", "1" if new_state else "0")
    finally:
        storage.close()
    return back(f"/gpu/settings?{urlencode({'profile': pid})}",
                f"Профиль «{profiles[pid].get('name') or pid}» {'включён' if new_state else 'выключен'}")


@app.post("/gpu/settings/profile/create")
def gpu_settings_profile_create():
    import re
    import olx_watcher
    name = (request.form.get("name") or "").strip()
    if not name:
        abort(400)
    raw_id = (request.form.get("id") or "").strip().lower()
    pid = re.sub(r"[^a-z0-9_-]+", "-", raw_id).strip("-_")[:32] if raw_id else _slugify_profile(name)
    if not pid:
        abort(400)
    base_cfg = _personal_base_config()
    storage = _personal_storage()
    try:
        existing_ids = {p["id"] for p in olx_watcher.effective_config(base_cfg, storage).get("profiles", [])}
        if pid in existing_ids:
            pid = f"{pid[:26]}-{int(time.time()) % 10000}"
        profile: dict = {
            "id": pid,
            "name": name,
            "enabled": True,
            "gpu_series_filter": False,
            "search_urls": _parse_urls_field(request.form.get("search_urls", "")),
            "required_any_keywords": _parse_words_field(request.form.get("required_any_keywords", "")),
            "excluded_any_keywords": _parse_words_field(request.form.get("excluded_any_keywords", "")),
            "hard_excluded_keywords": [],
            "foreign_vendor_keywords": [],
            "model_number_keywords": [],
            "outdated_keywords": [],
            "mining_keywords": [],
            "risk_keywords": [],
            "models": [],
        }
        raw_price = (request.form.get("max_price_kzt") or "").strip()
        if raw_price:
            try:
                profile["max_price_kzt"] = max(0, int(raw_price))
            except ValueError:
                abort(400)
        custom = _load_meta_json(storage, "personal_profiles", list)
        custom.append(profile)
        _save_meta_json(storage, "personal_profiles", custom)
        storage.set_setting(f"profile_enabled:{pid}", "1")
    finally:
        storage.close()
    return back(f"/gpu/settings?{urlencode({'profile': pid})}", f"Профиль «{name}» создан")


@app.post("/gpu/settings/profile/add-url")
def gpu_settings_profile_add_url():
    import olx_feed
    import olx_watcher
    pid = (request.form.get("profile_id") or "").strip()
    query = (request.form.get("query") or "").strip()
    city = (request.form.get("city") or "list").strip()
    if not pid or not query:
        abort(400)
    if query.startswith(("http://", "https://")):
        url = query
    else:
        def _opt_int(val: str) -> int | None:
            val = val.strip()
            if not val:
                return None
            try:
                return max(0, int(val))
            except ValueError:
                abort(400)
        p_from = _opt_int(request.form.get("price_from", ""))
        p_to = _opt_int(request.form.get("price_to", ""))
        url = olx_feed.build_search_url(query, city if city in olx_feed.CITIES else "list", p_from, p_to)
        if not url:
            abort(400)

    base_cfg = _personal_base_config()
    storage = _personal_storage()
    try:
        eff = olx_watcher.effective_config(base_cfg, storage)
        profiles = {p["id"]: p for p in eff.get("profiles", [])}
        if pid not in profiles:
            abort(404)
        merged = olx_watcher.merge_profile(eff, profiles[pid])
        urls = list(merged.get("search_urls") or [])
        if url not in urls:
            urls.append(url)
        custom = [p for p in _load_meta_json(storage, "personal_profiles", list) if isinstance(p, dict)]
        entry = next((p for p in custom if p.get("id") == pid), None)
        if entry is None:
            entry = {"id": pid}
            custom.append(entry)
        entry["search_urls"] = urls
        _save_meta_json(storage, "personal_profiles", custom)
    finally:
        storage.close()
    return back(f"/gpu/settings?{urlencode({'profile': pid})}", "Ссылка добавлена в профиль")


@app.post("/gpu/settings/profile/save")
def gpu_settings_profile_save():
    import olx_watcher
    pid = (request.form.get("profile_id") or "").strip()
    name = (request.form.get("name") or "").strip()
    if not pid or not name:
        abort(400)
    base_cfg = _personal_base_config()
    storage = _personal_storage()
    try:
        eff = olx_watcher.effective_config(base_cfg, storage)
        if pid not in {p["id"] for p in eff.get("profiles", [])}:
            abort(404)
        enabled = request.form.get("enabled") == "1"
        profile_data: dict = {
            "id": pid,
            "name": name,
            "enabled": enabled,
            "gpu_series_filter": request.form.get("gpu_series_filter") == "1",
            "search_urls": _parse_urls_field(request.form.get("search_urls", "")),
            "models": _parse_models_field(request.form.get("models", "")),
        }
        for key, _lbl, _hint in PERSONAL_KEYWORD_FIELDS:
            profile_data[key] = _parse_words_field(request.form.get(key, ""))
        raw_price = (request.form.get("max_price_kzt") or "").strip()
        if raw_price:
            try:
                profile_data["max_price_kzt"] = max(0, int(raw_price))
            except ValueError:
                abort(400)

        custom = [p for p in _load_meta_json(storage, "personal_profiles", list)
                  if isinstance(p, dict) and p.get("id") != pid]
        custom.append(profile_data)
        _save_meta_json(storage, "personal_profiles", custom)
        storage.set_setting(f"profile_enabled:{pid}", "1" if enabled else "0")
    finally:
        storage.close()
    return back(f"/gpu/settings?{urlencode({'profile': pid})}", f"Профиль «{name}» сохранён")


@app.post("/gpu/settings/profile/reset")
def gpu_settings_profile_reset():
    pid = (request.form.get("profile_id") or "").strip()
    if not pid:
        abort(400)
    storage = _personal_storage()
    try:
        custom = [p for p in _load_meta_json(storage, "personal_profiles", list)
                  if isinstance(p, dict) and p.get("id") != pid]
        _save_meta_json(storage, "personal_profiles", custom)
        storage.connection.execute("DELETE FROM meta WHERE key=?", (f"profile_enabled:{pid}",))
        storage.connection.commit()
    finally:
        storage.close()
    return back(f"/gpu/settings?{urlencode({'profile': pid})}", "Настройки профиля сброшены к config.yaml")


@app.post("/gpu/settings/profile/delete")
def gpu_settings_profile_delete():
    pid = (request.form.get("profile_id") or "").strip()
    if not pid:
        abort(400)
    base_ids = {p.get("id") for p in (_personal_base_config().get("profiles") or []) if isinstance(p, dict)}
    if pid in base_ids:
        abort(400)
    storage = _personal_storage()
    try:
        custom = [p for p in _load_meta_json(storage, "personal_profiles", list)
                  if isinstance(p, dict) and p.get("id") != pid]
        _save_meta_json(storage, "personal_profiles", custom)
        storage.connection.execute("DELETE FROM meta WHERE key=?", (f"profile_enabled:{pid}",))
        storage.connection.commit()
    finally:
        storage.close()
    return back("/gpu/settings", f"Профиль «{pid}» удалён")


@app.post("/gpu/settings/test")
def gpu_settings_test():
    import olx_watcher
    pid = (request.form.get("profile_id") or "gpu").strip()
    title = (request.form.get("title") or "").strip()
    desc = (request.form.get("description") or "").strip()
    raw_price = (request.form.get("price") or "").strip()
    price_val: int | None = None
    if raw_price:
        try:
            price_val = int(raw_price.replace(" ", ""))
        except ValueError:
            price_val = None

    base_cfg = _personal_base_config()
    storage = _personal_storage()
    try:
        eff = olx_watcher.effective_config(base_cfg, storage)
    finally:
        storage.close()
    profiles = {p["id"]: p for p in eff.get("profiles", [])}
    p_cfg = olx_watcher.merge_profile(eff, profiles.get(pid, {"id": pid}))
    listing = olx_watcher.assess(
        olx_watcher.Listing("TEST", "https://olx.kz/test", title, price_val, desc, profile_id=pid),
        p_cfg,
    )
    reason = olx_watcher.evaluate(listing, p_cfg)
    mining = olx_watcher.is_mining_card(listing, p_cfg)
    p_lbl = olx_watcher.price_label(listing, p_cfg)

    status_pill_html = (
        f"<span class='pill bad'>❌ Отсеется: {escape(reason)}</span>" if reason
        else "<span class='pill good'>✅ Пройдёт фильтр и уйдёт в Telegram</span>"
    )
    details = []
    if listing.model:
        details.append(f"Модель: <b>{escape(listing.model)}</b>")
    if p_lbl:
        details.append(escape(p_lbl))
    if mining:
        details.append("⛏ Майнинговая карта")
    if listing.risk_flags:
        details.append(f"⚠️ Риски: {escape(listing.risk_flags)}")
    details_html = f"<div class=small style='margin-top:6px'>{' · '.join(details)}</div>" if details else ""
    result_html = (
        f"<div style='padding:10px 12px;border:1px solid var(--line);border-radius:10px;background:var(--surface-2)'>"
        f"{status_pill_html}{details_html}</div>"
    )
    return _render_personal_settings(pid, result_html, {"title": title, "price": raw_price, "description": desc})


# Старые адреса личного режима — на новые, чтобы закладки не ломались.
for old, new in {"/passed": "/gpu/passed", "/today": "/gpu/today", "/mining": "/gpu/mining",
                 "/all": "/gpu/all", "/market": "/gpu/market"}.items():
    app.add_url_rule(old, f"legacy_{old.strip('/')}", (lambda target: lambda: redirect(target))(new))
app.add_url_rule("/price/<ad_id>", "legacy_price", lambda ad_id: redirect(f"/gpu/price/{ad_id}"))


if __name__ == "__main__":
    # Список адресов через пробел. По умолчанию только localhost; на сервере
    # systemd добавляет адрес Tailscale — панель открывается с Mac и телефона,
    # но не выставлена ни в интернет, ни в домашнюю сеть.
    listen = os.getenv("DASHBOARD_LISTEN", "127.0.0.1:5050")
    from waitress import serve
    print(f"Панель слушает: {listen}")
    serve(app, listen=listen, threads=4)
