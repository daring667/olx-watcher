"""Тесты техдолга: общий бюджет в бот/ленту и инвентаризация срезами."""
import dataclasses
import time

import olx_watcher as w
from analytics import config, inventory
from analytics.store import Store
from tests.test_analytics_stage4 import make_ad, seed_classified


def test_watcher_budget_acquire_record_and_penalize(tmp_path, monkeypatch):
    db_path = tmp_path / "analytics.sqlite3"
    monkeypatch.setattr(w, "_BUDGET_CACHE", {"at": 0.0, "cfg": None})
    monkeypatch.setattr(w, "load_config", lambda: {
        "analytics": {
            "enabled": True,
            "db_path": str(db_path),
            "budget": {"per_minute": 6000, "burst": 10},
        }
    })

    w.olx_budget_acquire("watcher", "listing")
    w.olx_budget_record("watcher", "listing", 200, ok=True, latency_ms=12)
    w.olx_budget_record("watcher", "listing", 429, ok=False)

    with Store(db_path) as store:
        rows = store.connection.execute(
            "SELECT service, kind, status, ok FROM request_log ORDER BY id"
        ).fetchall()
        assert [(r["service"], r["kind"], r["status"]) for r in rows] == [
            ("watcher", "listing", 200), ("watcher", "listing", 429),
        ]
        state = store.connection.execute(
            "SELECT paused_until FROM rate_budget WHERE name='olx'"
        ).fetchone()
        assert state["paused_until"] > time.time()


def test_watcher_budget_disabled_is_noop(monkeypatch):
    monkeypatch.setattr(w, "_BUDGET_CACHE", {"at": 0.0, "cfg": None})
    monkeypatch.setattr(w, "load_config", lambda: {"analytics": {"enabled": False}})
    assert w._analytics_budget_cfg() is None
    w.olx_budget_acquire("feed", "listing")  # не должно бросать


def _cards_html(ids, total_text):
    cards = "".join(
        f'<div data-cy="l-card" id="{ad_id}"><a href="https://www.olx.kz/d/obyavlenie/x-ID{ad_id}.html">x</a></div>'
        for ad_id in ids
    )
    return (
        "<html><body>"
        f'<span data-testid="total-count">{total_text}</span>'
        f'<div data-testid="listing-grid">{cards}</div>'
        "</body></html>"
    )


def test_inventory_slices_new_and_gone(monkeypatch, tmp_path):
    path = tmp_path / "analytics.sqlite3"
    cfg = dataclasses.replace(
        config.AnalyticsConfig(),
        enabled=True,
        db_path=path,
        collector=config.CollectorConfig(inventory_max_pages=3, inventory_max_details=10),
        categories=(config.CategoryConfig(id="gpu", name="Видеокарты",
                                           search_url="https://www.olx.kz/cat/videokarty/"),),
    )
    pages = {
        "https://www.olx.kz/cat/videokarty/": _cards_html([], "Мы нашли более 1 000 объявлений"),
        "https://www.olx.kz/cat/videokarty/alm/": _cards_html([1, 2], "Мы нашли 2 объявления"),
        "https://www.olx.kz/cat/videokarty/kar/": _cards_html([], "Мы нашли 0 объявлений"),
    }
    # остальные регионы — пустые срезы по умолчанию

    def fake_fetch_page(session, url, _cfg):
        base = url.split("?page=")[0]
        page_no = url.split("?page=")[1] if "?page=" in url else "1"
        if page_no != "1":
            return _cards_html([], "Мы нашли 2 объявления")
        return pages.get(base, _cards_html([], "Мы нашли 0 объявлений"))

    def fake_fetch_offer(session, ad_id, _cfg):
        return make_ad(int(ad_id))

    monkeypatch.setattr(inventory.collector, "_fetch_page", fake_fetch_page)
    monkeypatch.setattr(inventory.collector, "_fetch_offer", fake_fetch_offer)

    with Store(path) as store:
        # 1 уже известна, 3 активна но в инвентаризации не встретилась -> gone
        seed_classified(store, make_ad(1), now=100.0)
        seed_classified(store, make_ad(3), now=100.0)
        store.connection.execute("UPDATE ads SET group_key='gpu/rtx3060/12gb' WHERE ad_id='3'")
        store.connection.commit()

        result = inventory.collect_category(
            store, cfg, cfg.categories[0], session=object(),
        )
        assert result["seen"] == 2
        assert result["new"] == 1
        assert result["gone"] == 1
        assert result["complete"] == 1

        gone = store.connection.execute(
            "SELECT status, exit_kind FROM ads WHERE ad_id='3'"
        ).fetchone()
        assert (gone["status"], gone["exit_kind"]) == ("removed", "sold_proxy")
        assert store.connection.execute(
            "SELECT COUNT(*) FROM crawl_slices WHERE complete=1"
        ).fetchone()[0] >= 2


PRICE_LIST = """Монитор на 19 за 10000<br />
Монитор на 20 за 15000<br />
Оперативная память НОВАЯ ОЗУ DDR3 8 Гб цена 10 000<br />
Процессор i3 2100 3.4 GHz на 1155 сокет за 4000<br />
Процессор i5 3470 3.4 GHz на 1155 сокет за 12000<br />
Процессор i7 3770 3.9 GHz на 1155 сокет за 25000<br />
Материнская плата 1155 сокет цена 15000<br />
Жесткий диск НОВЫЙ 1000 Гб цена 25000<br />
Фото могу отправить в ватцап"""


def test_multilot_parse_items_from_real_listing():
    from analytics import multilots
    items, skipped = multilots.parse_items(PRICE_LIST)
    by_group = {(i.classification.group_key, i.price) for i in items}
    assert ("monitor/19", 10000) in by_group
    assert ("monitor/20", 15000) in by_group
    assert ("ram/ddr3/8gb", 10000) in by_group
    assert ("cpu/intel-i5-3470", 12000) in by_group
    assert ("cpu/intel-i7-3770", 25000) in by_group
    assert any(i.price == 25000 and i.classification.group_key.startswith("hdd/") for i in items)
    assert skipped == 0
    assert multilots.is_multi(items)


def test_multilot_creates_children_and_excludes_parent(tmp_path):
    from analytics import collector
    path = tmp_path / "analytics.sqlite3"
    cfg = dataclasses.replace(config.AnalyticsConfig(), enabled=True, db_path=path)
    ad = make_ad(249221322, title="Процессор i3 i5 i7 материнская плата 775 блок питание 1155",
                 price=5000, status="active")
    ad["description"] = PRICE_LIST

    with Store(path) as store:
        store.upsert_ad(ad, now=100.0)
        decision = collector.process_ad_record(store, cfg, ad, now=100.0)
        assert decision == "disputed"

        parent = store.connection.execute(
            "SELECT decision, decision_reason, in_stats FROM ads WHERE ad_id='249221322'"
        ).fetchone()
        assert (parent["decision"], parent["decision_reason"], parent["in_stats"]) == (
            "disputed", "lot", 0,
        )

        children = store.connection.execute(
            "SELECT ad_id, price, group_key, in_stats, decision FROM ads WHERE ad_id LIKE '249221322#%' ORDER BY price"
        ).fetchall()
        assert len(children) >= 6
        assert all(c["decision"] == "accepted" and c["in_stats"] == 1 for c in children)
        assert any(c["group_key"] == "cpu/intel-i5-3470" and c["price"] == 12000 for c in children)

        # Полный разбор — родителя в очереди нет; повторный проход не плодит детей
        assert store.connection.execute(
            "SELECT COUNT(*) FROM review_queue WHERE ad_id='249221322' AND status='open'"
        ).fetchone()[0] == 0
        collector.process_ad_record(store, cfg, ad, now=200.0)
        again = store.connection.execute(
            "SELECT COUNT(*) FROM ads WHERE ad_id LIKE '249221322#%'"
        ).fetchone()[0]
        assert again == len(children)


def test_single_item_ad_not_split(tmp_path):
    from analytics import collector
    path = tmp_path / "analytics.sqlite3"
    cfg = dataclasses.replace(config.AnalyticsConfig(), enabled=True, db_path=path)
    ad = make_ad(77, title="Видеокарта ASUS RTX 3060 12GB")
    ad["description"] = "Продам видеокарту за 150000, состояние отличное."
    with Store(path) as store:
        store.upsert_ad(ad, now=100.0)
        decision = collector.process_ad_record(store, cfg, ad, now=100.0)
        assert decision == "accepted"
        assert store.connection.execute(
            "SELECT COUNT(*) FROM ads WHERE ad_id LIKE '77#%'"
        ).fetchone()[0] == 0


def test_effective_cfg_meta_overrides(tmp_path):
    from analytics import collector
    from analytics.db import set_meta
    path = tmp_path / "analytics.sqlite3"
    cfg = config.AnalyticsConfig(db_path=path)
    with Store(path) as store:
        set_meta(store.connection, "collect_interval_seconds", "120")
        set_meta(store.connection, "views_every_hours", "4")
        set_meta(store.connection, "refresh_per_run", "9")
        store.connection.commit()
        eff = collector.effective_cfg(store, cfg)
        assert eff.collector.new_every_seconds == 120
        assert eff.pageviews.every_hours == 4.0
        assert eff.collector.refresh_per_run == 9
        assert eff.collector.max_pages == cfg.collector.max_pages


def test_dashboard_settings_and_filters(tmp_path, monkeypatch):
    import dashboard
    from analytics import aggregate
    watcher_db = tmp_path / "watcher.sqlite3"
    analytics_db = tmp_path / "analytics.sqlite3"
    now = time.time()
    with Store(analytics_db) as store:
        seed_classified(store, make_ad(41), now=now - 3600)
        aggregate.build_daily_recent(store, 2, now=now)
    monkeypatch.setattr(dashboard, "DB", watcher_db)
    monkeypatch.setattr(dashboard, "analytics_path", lambda: analytics_db)
    client = dashboard.app.test_client()

    page = client.get("/analytics/settings")
    assert page.status_code == 200
    assert "Настройки сбора" in page.get_data(as_text=True)
    assert "Как обновляется поиск" in page.get_data(as_text=True)

    saved = client.post("/analytics/settings", data={
        "collect_interval_seconds": "120",
        "views_every_hours": "4",
        "refresh_per_run": "9",
        "new_max_pages": "2",
        "new_max_details_per_run": "50",
        "views_max_per_run": "500",
    }, headers={"Origin": "http://localhost"})
    assert saved.status_code == 302
    with Store(analytics_db) as store:
        from analytics.db import get_meta
        assert get_meta(store.connection, "collect_interval_seconds") == "120"
        assert get_meta(store.connection, "views_every_hours") == "4.0"

    filtered = client.get("/analytics?cat=gpu&period=30&region=" + "Алматинская%20область" + "&q=rtx3060")
    assert filtered.status_code == 200
    assert "gpu/rtx3060/12gb" in filtered.get_data(as_text=True)

    bad = client.post("/analytics/settings", data={"collect_interval_seconds": "10"},
                      headers={"Origin": "http://localhost"})
    assert bad.status_code == 400


def test_quality_scan_finds_suspects(tmp_path):
    from analytics import quality
    path = tmp_path / "analytics.sqlite3"
    note = time.time()
    with Store(path) as store:
        # GT 7600 ошибочно в rx7600 (старая ошибка правил)
        bad = make_ad(901, title="Видиокарта MSI GeForce 7600 GT", price=2000)
        store.upsert_ad(bad, now=note)
        store.connection.execute("UPDATE ads SET group_key='gpu/rx7600', decision='accepted', in_stats=1 WHERE ad_id='901'")
        # Неявная модель: группа выведена из голого числа
        impl = make_ad(902, title="Видеокарта 3060 Ti 8Gb Gainward", price=150000)
        store.upsert_ad(impl, now=note)
        store.connection.execute("UPDATE ads SET group_key='gpu/rtx3060-ti/8gb', decision='accepted', in_stats=1 WHERE ad_id='902'")
        # Лот с прайсом, но без детей и в disputed
        lot = make_ad(903, title="Процессоры разные", price=5000)
        lot["description"] = PRICE_LIST
        store.upsert_ad(lot, now=note)
        store.connection.execute("UPDATE ads SET group_key='cpu/other', decision='disputed', decision_reason='lot', in_stats=0 WHERE ad_id='903'")
        # Корректная карточка не должна попадать ни в один паттерн
        ok = make_ad(904, title="Видеокарта ASUS RTX 3060 12GB")
        seed_classified(store, ok, now=note)
        store.connection.commit()

        result = quality.scan(store)
        assert "901" in result["brand_mismatch"]["examples"]
        assert "902" in result["implicit_gpu"]["examples"]
        assert "903" in result["lot_unparsed"]["examples"]
        for data in result.values():
            assert "904" not in data["examples"]

        summary = quality.scan_summary(store)
        assert summary["suspicious_total"] >= 3


def test_multilot_bare_cpu_lines_without_noun():
    from analytics import multilots
    items, skipped = multilots.parse_items(
        "i3 12100F цена 45 000<br />i5 12400F цена 60 000<br />"
        "Есть новая материнская плата Gigabyte B760 на DDR5 цена 25 000"
    )
    assert [(i.classification.group_key, i.price) for i in items] == [
        ("cpu/intel-i3-12100f", 45000),
        ("cpu/intel-i5-12400f", 60000),
        ("mb/b760", 25000),
    ]
    assert skipped == 0
