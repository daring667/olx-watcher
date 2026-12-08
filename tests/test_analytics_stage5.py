"""Тесты этапа 5: права доступа, вход подписчиков и аналитика в Mini App."""
import hashlib
import hmac
import json
import sqlite3
import time

import pytest

import analytics_web
from analytics import entitlements as ent
from analytics.store import Store
from tests.test_analytics_stage4 import make_ad, seed_classified

TOKEN = "123:TEST"
OWNER_ID = 1


def watcher_db(path, users):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE users (chat_id TEXT PRIMARY KEY, paid_until REAL, blocked INTEGER DEFAULT 0)")
    for chat_id, paid_until, blocked in users:
        con.execute("INSERT INTO users VALUES(?, ?, ?)", (str(chat_id), paid_until, blocked))
    con.commit()
    con.close()


def login_params(user_id, *, age=0, token=TOKEN, **extra):
    params = {"id": str(user_id), "first_name": "Тест", "auth_date": str(int(time.time()) - age), **extra}
    check = "\n".join(f"{k}={params[k]}" for k in sorted(params))
    secret = hashlib.sha256(token.encode()).digest()
    params["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return params


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_BOT_USERNAME", "testbot")
    monkeypatch.setenv("ANALYTICS_BOT_USERNAME", "testbot")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", str(OWNER_ID))
    monkeypatch.delenv("ANALYTICS_WEB_SECRET", raising=False)

    wpath = tmp_path / "watcher.sqlite3"
    apath = tmp_path / "analytics.sqlite3"
    now = time.time()
    watcher_db(wpath, [(777, now + 86400, 0), (888, now - 86400, 0), (999, now + 86400, 1)])

    with Store(apath) as store:
        seed_classified(store, make_ad(11), now=now - 3600)
        from analytics import aggregate
        aggregate.build_daily_recent(store, 2, now=now)

    monkeypatch.setattr(analytics_web, "watcher_path", lambda: wpath)
    monkeypatch.setattr(analytics_web, "analytics_db_path", lambda: apath)
    analytics_web._cache.clear()
    analytics_web._rate.clear()
    client = analytics_web.app.test_client()
    client.wpath, client.apath = wpath, apath
    return client


def test_entitlements_priority_and_expiry(tmp_path):
    path = tmp_path / "analytics.sqlite3"
    now = time.time()
    with Store(path) as store:
        ent.grant(store.connection, "555", days=7, source="manual", now=now)
        assert ent.has_access("555", analytics_conn=store.connection, now=now) == (True, "manual")
        ent.revoke(store.connection, "555", now=now)
        assert ent.has_access("555", analytics_conn=store.connection, now=now)[0] is False

        ent.grant(store.connection, "556", days=None, source="manual", now=now - 10 * 86400)
        assert ent.has_access("556", analytics_conn=store.connection, now=now)[0] is True

        # Владелец проходит без записей
        assert ent.has_access("1", owner_ids={"1"}, now=now) == (True, "owner")


def test_telegram_login_validation():
    params = login_params(777)
    assert analytics_web.validate_telegram_login(params, TOKEN) is not None
    assert analytics_web.validate_telegram_login(params, "999:OTHER") is None
    assert analytics_web.validate_telegram_login(login_params(777, age=90000), TOKEN) is None
    tampered = dict(params, id="888")
    assert analytics_web.validate_telegram_login(tampered, TOKEN) is None


def test_web_login_access_and_no_access(web):
    page = web.get("/login")
    assert page.status_code == 200
    assert "telegram-widget" in page.get_data(as_text=True)
    assert "testbot" in page.get_data(as_text=True)

    assert web.get("/").status_code == 302  # без входа — на /login

    auth = web.get("/auth/telegram", query_string=login_params(777))
    assert auth.status_code == 302
    home = web.get("/")
    assert home.status_code == 200
    assert "Видеокарты" in home.get_data(as_text=True)
    headers = home.headers
    assert headers.get("X-Frame-Options") == "DENY"
    assert "Content-Security-Policy" in headers


def test_web_blocks_expired_and_blocked_users(web):
    web.get("/auth/telegram", query_string=login_params(888))
    assert web.get("/").status_code == 403

    web2 = analytics_web.app.test_client()
    web2.get("/auth/telegram", query_string=login_params(999))
    assert web2.get("/").status_code == 403

    forged = analytics_web.app.test_client()
    assert forged.get("/auth/telegram", query_string=login_params(777, token="999:X")).status_code == 401


def test_miniapp_analytics_overview_and_queue(tmp_path, monkeypatch):
    import dashboard
    import miniapp
    import olx_watcher
    from feed_db import FeedDB

    apath = tmp_path / "analytics.sqlite3"
    now = time.time()
    with Store(apath) as store:
        seed_classified(store, make_ad(21), now=now - 3600)
        border = make_ad(22, title="Видеокарта без модели")
        store.upsert_ad(border, now=now)
        from analytics import classify
        clf = classify.classify(border["title"], "", "videokarty")
        store.apply_classification("22", clf, now=now)
        store.enqueue_review("22", source="disputed", reason=clf.reason, now=now)
        from analytics import aggregate
        aggregate.build_daily_recent(store, 2, now=now)

    # Истёкший пользователь для проверки 403
    state_path = tmp_path / "app.sqlite3"
    storage = olx_watcher.Storage(state_path)
    FeedDB(storage.connection).touch_user({"id": 555, "first_name": "Без доступа"}, 0)
    storage.connection.execute("UPDATE users SET paid_until=1, plan='trial' WHERE chat_id='555'")
    storage.connection.commit()
    storage.close()

    config = {"feed": {"enabled": True, "trial_days": 3, "max_watches": 2,
                       "price_kzt": 5000, "period_days": 30}}
    monkeypatch.setattr(olx_watcher, "STATE_PATH", state_path)
    monkeypatch.setattr(miniapp, "context", lambda: (config, TOKEN, {str(OWNER_ID)}))
    monkeypatch.setattr(dashboard, "analytics_path", lambda: apath)
    client = miniapp.app.test_client()

    def call(method, path, user_id=777, json_body=None):
        from tests.test_miniapp import init_data
        return client.open("/api/" + path, method=method,
                           headers={"X-Telegram-Init-Data": init_data(user_id)},
                           json=json_body)

    overview = call("GET", "analytics/overview?cat=gpu&period=all")
    assert overview.status_code == 200, overview.get_data(as_text=True)
    data = overview.get_json()
    assert data["ready"] is True
    assert data["totals"]["active"] >= 1
    assert any(g["group_key"] == "gpu/rtx3060/12gb" for g in data["groups"])

    # Истёкший доступ — 403, очередь владельцу недоступна обычному пользователю
    assert call("GET", "analytics/overview", user_id=555).status_code == 403
    assert call("GET", "analytics/queue", user_id=777).status_code == 403

    queue = call("GET", "analytics/queue", user_id=OWNER_ID)
    assert queue.status_code == 200
    assert [i["ad_id"] for i in queue.get_json()["items"]] == ["22"]

    accepted = call("POST", "analytics/queue/22/accept", user_id=OWNER_ID,
                    json_body={"group": "gpu/other"})
    assert accepted.status_code == 200, accepted.get_data(as_text=True)
    with Store(apath) as store:
        label = store.connection.execute("SELECT decision, source FROM labels WHERE ad_id='22'").fetchone()
        assert (label["decision"], label["source"]) == ("accepted", "disputed")
