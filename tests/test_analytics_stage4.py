"""Тесты этапа 4: дневные агрегаты, архив Live→Archive и админ-аналитика в панели."""
import time
from datetime import datetime, timedelta, timezone

import dashboard
from analytics import aggregate, classify
from analytics.store import Store

TZ5 = timezone(timedelta(hours=5))


def make_ad(ad_id, *, title="Видеокарта ASUS RTX 3060 12GB", price=150000, status="active",
            created=None, valid_to=None, seller_id=42):
    created = created or datetime(2026, 12, 1, 12, 0, tzinfo=TZ5)
    return {
        "id": ad_id,
        "url": f"https://www.olx.kz/d/obyavlenie/x-ID{ad_id}.html",
        "title": title,
        "description": "",
        "category": {"id": 458},
        "params": [
            {"key": "price", "value": {"value": price, "currency": "KZT"}},
            {"key": "subcategory", "value": {"key": "videokarty"}},
        ],
        "location": {"city": {"name": "Алматы"}, "region": {"name": "Алматинская область"}},
        "user": {"id": seller_id, "name": "Продавец"},
        "business": False,
        "created_time": created.isoformat(),
        "last_refresh_time": created.isoformat(),
        "valid_to_time": valid_to or (created + timedelta(days=30)).isoformat(),
        "status": status,
    }


def seed_classified(store, ad, now):
    store.upsert_ad(ad, now=now)
    clf = classify.classify(ad["title"], "", "videokarty")
    store.apply_classification(str(ad["id"]), clf, now=now)
    return clf


def test_build_daily_rows_and_idempotent(tmp_path):
    path = tmp_path / "analytics.sqlite3"
    day0 = datetime(2026, 12, 1, 12, 0, tzinfo=TZ5)
    day2 = datetime(2026, 12, 3, 12, 0, tzinfo=TZ5)

    with Store(path) as store:
        for idx, price in enumerate((100000, 150000, 200000), start=1):
            seed_classified(store, make_ad(idx, price=price, created=day0), now=day0.timestamp())
            store.record_views(str(idx), 10 * idx, now=day0.timestamp() + 3600)
        # Третье объявление снято на второй день
        store.connection.execute(
            "UPDATE ads SET status='removed', closed_at=?, exit_kind='sold_proxy' WHERE ad_id='3'",
            (day2.timestamp(),),
        )
        store.connection.commit()

        n1 = aggregate.build_daily(store, day0.date())
        n2 = aggregate.build_daily(store, day0.date())
        assert n1 == n2 > 0  # идемпотентно

        group = store.connection.execute(
            "SELECT active_n, new_n, median_price, p25_price, p75_price "
            "FROM market_daily WHERE day='2026-12-01' AND group_key='gpu/rtx3060/12gb' AND region=''"
        ).fetchone()
        assert group is not None
        assert (group["active_n"], group["new_n"]) == (3, 3)
        assert group["median_price"] == 150000
        assert group["p25_price"] == 125000
        assert group["p75_price"] == 175000

        cat = store.connection.execute(
            "SELECT active_n FROM market_daily WHERE day='2026-12-01' AND group_key='cat:gpu' AND region=''"
        ).fetchone()
        assert cat["active_n"] == 3

        aggregate.build_daily(store, day2.date())
        closed = store.connection.execute(
            "SELECT active_n, closed_n, sold_proxy_n FROM market_daily "
            "WHERE day='2026-12-03' AND group_key='gpu/rtx3060/12gb' AND region=''"
        ).fetchone()
        assert (closed["active_n"], closed["closed_n"], closed["sold_proxy_n"]) == (2, 1, 1)


def test_archive_old_moves_closed_keeps_live_and_labels(tmp_path):
    path = tmp_path / "analytics.sqlite3"
    archive_path = tmp_path / "analytics_archive.sqlite3"
    now = time.time()
    old_ts = now - 60 * 86400
    recent_ts = now - 10 * 86400

    with Store(path) as store:
        # Старое закрытое объявление со снимком и просмотрами
        old = make_ad(1, status="removed", created=datetime.fromtimestamp(old_ts, TZ5))
        seed_classified(store, old, now=old_ts)
        store.connection.execute(
            "UPDATE ads SET closed_at=?, exit_kind='sold_proxy' WHERE ad_id='1'", (old_ts,)
        )
        store.connection.commit()
        store.record_views("1", 42, now=old_ts + 100)

        # Недавнее закрытое и активное остаются в Live
        recent = make_ad(2, status="removed", created=datetime.fromtimestamp(recent_ts, TZ5))
        seed_classified(store, recent, now=recent_ts)
        store.connection.execute(
            "UPDATE ads SET closed_at=? WHERE ad_id='2'", (recent_ts,)
        )
        store.connection.commit()
        seed_classified(store, make_ad(3), now=now)

        # Старое закрытое, но с открытой задачей — не архивируем
        queued = make_ad(4, status="removed", created=datetime.fromtimestamp(old_ts, TZ5))
        seed_classified(store, queued, now=old_ts)
        store.connection.execute(
            "UPDATE ads SET closed_at=? WHERE ad_id='4'", (old_ts,)
        )
        store.connection.commit()
        store.enqueue_review("4", source="disputed", reason="borderline", now=old_ts)

        # Метка админа остаётся в Live даже после архивации карточки
        store.connection.execute(
            "INSERT INTO labels(ad_id, decision, group_key, source, created_at) "
            "VALUES('1', 'accepted', 'gpu/rtx3060/12gb', 'manual', ?)",
            (old_ts,),
        )
        store.connection.commit()

        result = aggregate.archive_old(store, archive_path, after_days=45, now=now)
        assert result["archived"] == 1
        assert result["snapshots"] >= 1
        assert result["views"] == 1

        live_ids = {r[0] for r in store.connection.execute("SELECT ad_id FROM ads")}
        assert live_ids == {"2", "3", "4"}
        assert "1" in store.known_ids()  # archived_ids работает как индекс

        label = store.connection.execute("SELECT decision FROM labels WHERE ad_id='1'").fetchone()
        assert label["decision"] == "accepted"

        # Повторный запуск ничего не переносит
        again = aggregate.archive_old(store, archive_path, after_days=45, now=now)
        assert again["archived"] == 0

    with Store(archive_path) as archive:
        row = archive.connection.execute("SELECT title, price FROM ads WHERE ad_id='1'").fetchone()
        assert row["price"] == 150000
        views = archive.connection.execute(
            "SELECT views FROM view_snapshots WHERE ad_id='1'"
        ).fetchone()
        assert views["views"] == 42


def test_dashboard_analytics_pages_and_queue_actions(tmp_path, monkeypatch):
    watcher_db = tmp_path / "watcher.sqlite3"
    analytics_db = tmp_path / "analytics.sqlite3"
    now = time.time()

    with Store(analytics_db) as store:
        seed_classified(store, make_ad(11), now=now - 3600)
        border = make_ad(12, title="Видеокарта без модели")
        store.upsert_ad(border, now=now)
        clf = classify.classify(border["title"], "", "videokarty")
        store.apply_classification("12", clf, now=now)
        store.enqueue_review("12", source="disputed", reason=clf.reason, now=now)
        aggregate.build_daily_recent(store, 2, now=now)

    monkeypatch.setattr(dashboard, "DB", watcher_db)
    monkeypatch.setattr(dashboard, "analytics_path", lambda: analytics_db)
    client = dashboard.app.test_client()

    for url in ("/analytics", "/analytics?cat=gpu&period=all", "/analytics/queue",
                "/analytics/quality", "/analytics/group?key=gpu%2Frtx3060%2F12gb"):
        response = client.get(url)
        assert response.status_code == 200, url
        assert "Аналитика" in response.get_data(as_text=True)

    queue_html = client.get("/analytics/queue").get_data(as_text=True)
    assert "Видеокарта без модели" in queue_html

    response = client.post(
        "/analytics/queue/12/accept",
        data={"group": "gpu/rtx3060/12gb", "comment": "модель в фото"},
        headers={"Origin": "http://localhost"},
    )
    assert response.status_code == 302

    with Store(analytics_db) as store:
        assert store.connection.execute(
            "SELECT COUNT(*) FROM review_queue WHERE status='open'"
        ).fetchone()[0] == 0
        label = store.connection.execute(
            "SELECT decision, group_key, source FROM labels WHERE ad_id='12'"
        ).fetchone()
        assert (label["decision"], label["group_key"], label["source"]) == (
            "accepted", "gpu/rtx3060/12gb", "disputed",
        )

    # Чужой Origin по-прежнему блокируется общим before_request
    assert client.post(
        "/analytics/queue/12/reject", data={}, headers={"Origin": "https://evil.example"}
    ).status_code == 403
