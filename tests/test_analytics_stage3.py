"""Тесты этапа 3: миграции, выбросы цен, жизненный цикл, аудит и очередь админа."""
import dataclasses
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from analytics import aggregate, classify, collector, config, db, review
from analytics.store import Store


def make_ad(
    ad_id: int,
    *,
    title: str = "Видеокарта ASUS RTX 3060 12GB",
    price: int | None = 150000,
    currency: str = "KZT",
    budget: bool = False,
    arranged: bool = False,
    seller_id: int = 10,
    status: str = "active",
    subcategory: str = "videokarty",
    created_time: str | None = None,
    valid_to_time: str | None = None,
):
    now_dt = datetime(2026, 12, 1, 12, 0, tzinfo=timezone(timedelta(hours=5)))
    return {
        "id": ad_id,
        "url": f"https://www.olx.kz/d/obyavlenie/x-ID{ad_id}.html",
        "title": title,
        "description": "",
        "category": {"id": 458},
        "params": [
            {
                "key": "price",
                "value": {
                    "value": price,
                    "currency": currency,
                    "budget": budget,
                    "arranged": arranged,
                },
            },
            {"key": "subcategory", "value": {"key": subcategory}},
        ],
        "location": {"city": {"name": "Алматы"}, "region": {"name": "Алматинская область"}},
        "user": {"id": seller_id, "name": "Продавец"},
        "business": False,
        "created_time": created_time or now_dt.isoformat(),
        "last_refresh_time": now_dt.isoformat(),
        "valid_to_time": valid_to_time or (now_dt + timedelta(days=30)).isoformat(),
        "status": status,
    }


def test_db_migration_preserves_stage2_rows(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE ads (
            ad_id TEXT PRIMARY KEY, url TEXT, title TEXT, description TEXT,
            subcategory TEXT, category_id INTEGER, price INTEGER, currency TEXT,
            price_kind TEXT, region TEXT, city TEXT, district TEXT,
            seller_id TEXT, seller_name TEXT, business INTEGER,
            created_at TEXT, last_refresh_at TEXT, valid_to TEXT,
            status TEXT, first_seen REAL NOT NULL, last_seen REAL NOT NULL,
            raw_json TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO ads(ad_id, title, price, status, first_seen, last_seen) "
        "VALUES('99', 'Видеокарта RTX 3060', 140000, 'active', 100.0, 200.0)"
    )
    conn.commit()
    conn.close()

    db.init(path)
    with db.connect(path) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(ads)")}
        assert {"group_key", "decision", "price_outlier", "in_stats", "life_id", "last_detail_at"} <= cols
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"review_queue", "labels"} <= tables
        row = conn.execute("SELECT title, in_stats FROM ads WHERE ad_id = '99'").fetchone()
        assert row["title"] == "Видеокарта RTX 3060"
        assert row["in_stats"] == 1


def test_outliers_exclude_non_stats_and_flag_explicit_mad_outlier(tmp_path):
    path = tmp_path / "analytics.sqlite3"
    now = time.time()
    out_cfg = config.OutlierConfig(k=3.5, borderline_ratio=0.7, min_group_size=6, window_days=45)

    with Store(path) as store:
        # 8 нормальных объявлений около 150k..160k
        prices = [148000, 150000, 152000, 154000, 155000, 158000, 160000, 162000]
        for idx, p in enumerate(prices, start=1):
            ad = make_ad(idx, price=p)
            store.upsert_ad(ad, now=now)
            store.apply_classification(str(idx), classify.classify(ad["title"], "", "videokarty"), now=now)

        # Явный выброс-приманка 10 000 тг — исключается из статистики, но не спамит очередь админа
        bait = make_ad(99, price=10000)
        store.upsert_ad(bait, now=now)
        store.apply_classification("99", classify.classify(bait["title"], "", "videokarty"), now=now)

        # Договорная (budget) — исключается из статистики
        neg = make_ad(100, price=150000, budget=True)
        store.upsert_ad(neg, now=now)
        store.apply_classification("100", classify.classify(neg["title"], "", "videokarty"), now=now)

        # Пограничное отклонение: при med=154500, MAD=4500 (sigma≈6672),
        # z=3.0 => 154500 + 3.0 * 6672 ≈ 174500 (между 2.45 и 3.5)
        border = make_ad(101, price=175000)
        store.upsert_ad(border, now=now)
        store.apply_classification("101", classify.classify(border["title"], "", "videokarty"), now=now)

        res = aggregate.recompute_outliers(store, out_cfg, now=now)
        assert res["outliers"] == 1
        assert res["borderline"] >= 1

        bait_row = store.connection.execute(
            "SELECT price_outlier, in_stats FROM ads WHERE ad_id = '99'"
        ).fetchone()
        assert (bait_row["price_outlier"], bait_row["in_stats"]) == (1, 0)

        neg_row = store.connection.execute(
            "SELECT price_outlier, in_stats FROM ads WHERE ad_id = '100'"
        ).fetchone()
        assert (neg_row["price_outlier"], neg_row["in_stats"]) == (0, 0)

        border_row = store.connection.execute(
            "SELECT price_outlier, in_stats FROM ads WHERE ad_id = '101'"
        ).fetchone()
        assert (border_row["price_outlier"], border_row["in_stats"]) == (0, 1)

        queued = {
            r["ad_id"]: r["reason"]
            for r in store.connection.execute("SELECT ad_id, reason FROM review_queue WHERE status = 'open'")
        }
        assert "99" not in queued
        assert queued.get("101") == "price_borderline"


def test_lifecycle_relist_merge_and_exit_kind(tmp_path):
    path = tmp_path / "analytics.sqlite3"
    lcfg = config.LifecycleConfig(relist_window_days=30, title_similarity=0.7, expired_window_days=2)
    t0 = datetime(2026, 11, 1, 12, 0, tzinfo=timezone(timedelta(hours=5)))
    t1 = t0 + timedelta(days=10)

    with Store(path) as store:
        ad1 = make_ad(1, title="Видеокарта MSI RTX 3060 12GB", price=150000, seller_id=77,
                      created_time=t0.isoformat(), valid_to_time=(t0 + timedelta(days=30)).isoformat())
        store.upsert_ad(ad1, now=t0.timestamp())
        store.apply_classification("1", classify.classify(ad1["title"], "", "videokarty"), now=t0.timestamp())
        life1, cnt1, _ = aggregate.link_life(store, "1", lcfg)
        assert (life1, cnt1) == ("1", 0)

        # Перевыкладка тем же продавцом через 10 дней с похожим заголовком и ценой
        ad2 = make_ad(2, title="Видеокарта MSI RTX 3060 12GB срочно", price=145000, seller_id=77,
                      created_time=t1.isoformat(), valid_to_time=(t1 + timedelta(days=30)).isoformat())
        store.upsert_ad(ad2, now=t1.timestamp())
        store.apply_classification("2", classify.classify(ad2["title"], "", "videokarty"), now=t1.timestamp())
        life2, cnt2, days2 = aggregate.link_life(store, "2", lcfg)
        assert life2 == "1"
        assert cnt2 == 1
        assert days2 >= 10.0

        # Повторный вызов link_life идемпотентен
        life2_again, cnt2_again, _ = aggregate.link_life(store, "2", lcfg)
        assert (life2_again, cnt2_again) == ("1", 1)

        # Снятие заметно раньше срока valid_to (через 12 дней при сроке 40) -> sold_proxy
        gone_early = aggregate.mark_gone(store, "2", lcfg, now=(t1 + timedelta(days=2)).timestamp())
        assert gone_early["exit_kind"] == "sold_proxy"
        assert gone_early["sale_price_estimate"] == 145000

        # Снятие около даты истечения -> expired без оценки продажи
        ad3 = make_ad(3, title="Видеокарта Palit RTX 3070 8GB", price=200000, seller_id=88,
                      created_time=t0.isoformat(), valid_to_time=(t0 + timedelta(days=30)).isoformat())
        store.upsert_ad(ad3, now=t0.timestamp())
        store.apply_classification("3", classify.classify(ad3["title"], "", "videokarty"), now=t0.timestamp())
        gone_exp = aggregate.mark_gone(store, "3", lcfg, now=(t0 + timedelta(days=30)).timestamp())
        assert gone_exp["exit_kind"] == "expired"
        assert gone_exp["sale_price_estimate"] is None


def test_audit_deterministic_and_review_metrics(tmp_path):
    path = tmp_path / "analytics.sqlite3"
    hits = [i for i in range(1000) if aggregate.should_audit(str(i), 0.02, now=1_700_000_000)]
    assert 5 <= len(hits) <= 45
    assert aggregate.should_audit("42", 0.02, now=1_700_000_000) == aggregate.should_audit("42", 0.02, now=1_700_000_000)

    with Store(path) as store:
        ad1 = make_ad(1, title="Видеокарта ASUS RTX 3060 12GB")
        ad2 = make_ad(2, title="Ноутбук Lenovo IdeaPad", subcategory="prochie")
        ad3 = make_ad(3, title="Видеокарта без модели")
        for item in (ad1, ad2, ad3):
            store.upsert_ad(item)
            clf = classify.classify(item["title"], "", item["params"][1]["value"]["key"])
            store.apply_classification(str(item["id"]), clf)

        store.enqueue_review("1", source="audit", reason="audit:accepted", priority=10, is_audit=1)
        store.enqueue_review("2", source="audit", reason="audit:rejected", priority=10, is_audit=1)
        store.enqueue_review("3", source="disputed", reason="borderline", priority=3, is_audit=0)

        assert len(review.list_queue(store)) == 3

        review.resolve(store, "1", "accepted", comment="верно")
        review.resolve(store, "2", "accepted", group_key="gpu/other", tags=["другое"])  # ложное отклонение
        review.resolve(store, "3", "rejected", tags=["не тот товар"])

        assert review.list_queue(store) == []
        report = review.quality_report(store)
        assert report["audit_accepted_total"] == 1
        assert report["precision_accepted"] == 1.0
        assert report["audit_rejected_total"] == 1
        assert report["false_rejected_rate"] == 1.0
        assert report["disputed_resolved"] == 1


def test_collector_refresh_handles_gone_and_reclassify(monkeypatch, tmp_path):
    path = tmp_path / "analytics.sqlite3"
    cfg = dataclasses.replace(
        config.AnalyticsConfig(),
        enabled=True,
        db_path=path,
        collector=config.CollectorConfig(refresh_per_run=5),
    )

    class FakeResp:
        def __init__(self, status_code, payload=None):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class FakeSession:
        def get(self, url, timeout=25):
            if url.endswith("/1/"):
                return FakeResp(410)
            return FakeResp(200, {"data": make_ad(2, price=130000)})

    with Store(path) as store:
        store.upsert_ad(make_ad(1, price=150000), now=100.0)
        store.upsert_ad(make_ad(2, price=140000), now=200.0)

        # Сначала переклассифицируем сырые данные
        re_res = collector.reclassify_all(store, cfg)
        assert re_res["total"] == 2
        assert re_res["accepted"] == 2

        # Затем refresh: 1 -> 410 (gone), 2 -> цена 130000 (changed)
        ref_res = collector.collect_refresh(store, cfg, FakeSession())
        assert ref_res == {"checked": 2, "changed": 1, "gone": 1}

        row1 = store.connection.execute("SELECT status, exit_kind, in_stats FROM ads WHERE ad_id = '1'").fetchone()
        assert (row1["status"], row1["exit_kind"], row1["in_stats"]) == ("removed", "sold_proxy", 0)
        row2 = store.connection.execute("SELECT price FROM ads WHERE ad_id = '2'").fetchone()
        assert row2["price"] == 130000


def test_configs_load_all_nine_categories():
    for filename in ("config.example.yaml", "config.yaml"):
        cfg = config.load(Path(__file__).resolve().parent.parent / filename)
        ids = [cat.id for cat in cfg.categories]
        assert ids == ["gpu", "cpu", "mb", "ram", "storage", "psu", "case", "monitor", "cooling"]
        assert all(cat.enabled for cat in cfg.categories)
