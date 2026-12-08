"""Тесты: раздел «Исключено из статистики», override и кликабельные плитки."""
import time

import dashboard
from analytics import aggregate, classify
from analytics.store import Store
from tests.test_analytics_stage4 import make_ad, seed_classified


def _seed(tmp_path, monkeypatch):
    watcher_db = tmp_path / "watcher.sqlite3"
    analytics_db = tmp_path / "analytics.sqlite3"
    now = time.time()
    with Store(analytics_db) as store:
        # Договорная цена (budget) — исключена из статистики
        neg = make_ad(51, title="Видеокарта ASUS RTX 3060 12GB", price=150000)
        neg["params"][0]["value"]["budget"] = True
        store.upsert_ad(neg, now=now)
        clf = classify.classify(neg["title"], "", "videokarty")
        store.apply_classification("51", clf, now=now)
        # Обычная принятая карточка
        seed_classified(store, make_ad(52), now=now)
        aggregate.build_daily_recent(store, 2, now=now)
    monkeypatch.setattr(dashboard, "DB", watcher_db)
    monkeypatch.setattr(dashboard, "analytics_path", lambda: analytics_db)
    return dashboard.app.test_client(), analytics_db


def test_excluded_page_and_reason_filter(tmp_path, monkeypatch):
    client, _db = _seed(tmp_path, monkeypatch)
    page = client.get("/analytics/excluded")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "Договорная цена" in html
    assert "Видеокарта ASUS RTX 3060 12GB" in html

    filtered = client.get("/analytics/excluded?reason=budget")
    assert filtered.status_code == 200
    assert "Видеокарта ASUS RTX 3060 12GB" in filtered.get_data(as_text=True)

    empty = client.get("/analytics/excluded?reason=outlier")
    assert empty.status_code == 200


def test_include_override_survives_recompute(tmp_path, monkeypatch):
    client, db_path = _seed(tmp_path, monkeypatch)
    resp = client.post(
        "/analytics/ads/51/include",
        data={"group": "gpu/rtx3060/12gb", "next": "/analytics/excluded?reason=budget"},
        headers={"Origin": "http://localhost"},
    )
    assert resp.status_code == 302

    with Store(db_path) as store:
        row = store.connection.execute(
            "SELECT decision, in_stats, stats_override FROM ads WHERE ad_id='51'"
        ).fetchone()
        assert (row["decision"], row["in_stats"], row["stats_override"]) == ("accepted", 1, 1)
        # Пересчёт выбросов не должен сбрасывать ручное включение
        aggregate.recompute_outliers(store, aggregate.OutlierConfig(), now=time.time())
        row = store.connection.execute(
            "SELECT in_stats, stats_override FROM ads WHERE ad_id='51'"
        ).fetchone()
        assert (row["in_stats"], row["stats_override"]) == (1, 1)

        # И обратное исключение тоже уважается пересчётом
        store.connection.execute("UPDATE ads SET stats_override=0 WHERE ad_id='52'")
        store.connection.commit()
    with Store(db_path) as store:
        aggregate.recompute_outliers(store, aggregate.OutlierConfig(), now=time.time())
        row = store.connection.execute(
            "SELECT in_stats FROM ads WHERE ad_id='52'"
        ).fetchone()
        assert row["in_stats"] == 0


def test_tiles_are_clickable(tmp_path, monkeypatch):
    client, _db = _seed(tmp_path, monkeypatch)
    overview = client.get("/analytics").get_data(as_text=True)
    assert "/analytics/ads?type=active" in overview
    assert "/analytics/ads?type=new" in overview
    assert "/analytics/ads?type=closed" in overview
    assert "/analytics/queue" in overview
    assert "/analytics/excluded" in overview

    quality = client.get("/analytics/quality").get_data(as_text=True)
    assert "/analytics/excluded?reason=outlier" in quality
    assert "/analytics/labels" in quality
    assert "/analytics/ads?pattern=brand_mismatch" in quality

    ads = client.get("/analytics/ads?type=active")
    assert ads.status_code == 200
    assert "Активные в статистике" in ads.get_data(as_text=True)

    labels = client.get("/analytics/labels")
    assert labels.status_code == 200


def test_negotiable_price_counts_in_stats_but_budget_does_not(tmp_path):
    path = tmp_path / "analytics.sqlite3"
    now = time.time()
    with Store(path) as store:
        neg = make_ad(61, title="Видеокарта ASUS RTX 3060 12GB", price=150000)
        neg["params"][0]["value"]["arranged"] = True
        store.upsert_ad(neg, now=now)
        clf = classify.classify(neg["title"], "", "videokarty")
        from analytics.store import price_fields
        assert price_fields(neg)[2] == "negotiable"
        store.apply_classification("61", clf, now=now)
        row = store.connection.execute("SELECT in_stats FROM ads WHERE ad_id='61'").fetchone()
        assert row["in_stats"] == 1

        aggregate.recompute_outliers(store, aggregate.OutlierConfig(), now=now)
        row = store.connection.execute("SELECT in_stats FROM ads WHERE ad_id='61'").fetchone()
        assert row["in_stats"] == 1
