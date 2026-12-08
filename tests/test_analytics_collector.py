"""Тесты сборщика: инкрементальный поток и снимки просмотров."""
import dataclasses

from analytics import collector, config, pageviews
from analytics.listing import ListingRef
from analytics.store import Store


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text="<html></html>"):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        return self._payload


def ad(ad_id):
    return {
        "id": int(ad_id),
        "url": f"https://www.olx.kz/d/obyavlenie/x-ID{ad_id}.html",
        "title": f"Видеокарта {ad_id}",
        "description": "",
        "category": {"id": 458},
        "params": [
            {"key": "price", "value": {"value": 100000, "currency": "KZT"}},
            {"key": "subcategory", "value": {"key": "videokarty"}},
        ],
        "location": {"city": {"name": "Алматы"}, "region": {"name": "Алматинская область"}},
        "user": {"id": 1, "name": "Продавец"},
        "business": False,
        "created_time": "2026-12-01T10:00:00+05:00",
        "last_refresh_time": "2026-12-07T10:00:00+05:00",
        "valid_to_time": "2026-12-31T10:00:00+05:00",
        "status": "active",
    }


class FakeSession:
    def __init__(self, pages, fail_details=()):
        self.pages = pages
        self.fail_details = set(fail_details)
        self.urls = []

    def get(self, url, timeout=25):
        self.urls.append(url)
        if "/api/v1/offers/" in url:
            ad_id = url.rstrip("/").split("/")[-1]
            if ad_id in self.fail_details:
                return FakeResponse(status_code=500)
            return FakeResponse(payload={"data": ad(ad_id)})
        for page_number, ids in self.pages.items():
            if (page_number == 1 and "page=" not in url) or url.endswith(f"page={page_number}"):
                return FakeResponse(text="html")
        return FakeResponse(text="html")


def make_config(path, **collector_overrides):
    return dataclasses.replace(
        config.AnalyticsConfig(),
        enabled=True,
        db_path=path,
        collector=config.CollectorConfig(**collector_overrides),
    )


def test_collect_new_stops_after_known_streak(monkeypatch, tmp_path):
    path = tmp_path / "analytics.sqlite3"
    cfg = make_config(path, max_pages=3, known_streak=2)
    session = FakeSession({1: ["3", "1", "2", "4"]})
    monkeypatch.setattr(
        collector, "extract_refs",
        lambda html, url: [ListingRef(ad_id=i, url=f"https://www.olx.kz/d/obyavlenie/x-ID{i}.html") for i in session.pages[1]],
    )
    with Store(path) as database:
        database.upsert_ad(ad(1))
        database.upsert_ad(ad(2))
        stats = collector.collect_new(database, cfg, cfg.categories[0], session)

    assert stats["pages"] == 1
    assert stats["seen"] == 3          # дошли до второго известного и остановились
    assert stats["stopped_by"] == 1
    assert stats["new"] == 1           # собрали только объявление 3
    assert stats["details"] == 1
    with Store(path) as database:
        assert database.known_ids() == {"1", "2", "3"}


def test_collect_new_survives_detail_error(monkeypatch, tmp_path):
    path = tmp_path / "analytics.sqlite3"
    cfg = make_config(path, max_pages=1, known_streak=10)
    session = FakeSession({1: ["7"]}, fail_details={"7"})
    monkeypatch.setattr(
        collector, "extract_refs",
        lambda html, url: [ListingRef(ad_id="7", url="https://www.olx.kz/d/obyavlenie/x-ID7.html")],
    )
    with Store(path) as database:
        stats = collector.collect_new(database, cfg, cfg.categories[0], session)
        assert stats["new"] == 0
        assert stats["details"] == 0
        assert database.known_ids() == set()


def test_collect_views_uses_active_ads(monkeypatch, tmp_path):
    path = tmp_path / "analytics.sqlite3"
    cfg = make_config(path, views_max_per_run=5)
    captured = {}

    def fake_fetch(ids, **kwargs):
        captured["ids"] = ids
        return pageviews.PageViewsResult(views={ids[0]: 50})

    monkeypatch.setattr(collector.pageviews, "fetch", fake_fetch)
    with Store(path) as database:
        database.upsert_ad(ad(11))
        result = collector.collect_views(database, cfg)

    assert captured["ids"] == ["11"]
    assert result == {"ads": 1, "updated": 1}
    with Store(path) as database:
        row = database.connection.execute("SELECT views FROM view_snapshots").fetchone()
        assert row["views"] == 50


def test_collect_views_skips_empty_values(monkeypatch, tmp_path):
    """Ответ с ошибкой не должен превращаться в снимок «0 просмотров»."""
    path = tmp_path / "analytics.sqlite3"
    cfg = make_config(path, views_max_per_run=5)
    monkeypatch.setattr(
        collector.pageviews, "fetch",
        lambda ids, **kwargs: pageviews.PageViewsResult(
            views={ids[0]: None}, errors=["Operation timed out"],
        ),
    )
    with Store(path) as database:
        database.upsert_ad(ad(11))
        result = collector.collect_views(database, cfg)

    assert result == {"ads": 1, "updated": 0}
    with Store(path) as database:
        assert database.connection.execute(
            "SELECT COUNT(*) FROM view_snapshots"
        ).fetchone()[0] == 0


def test_run_once_disabled_does_nothing(tmp_path):
    cfg = dataclasses.replace(config.AnalyticsConfig(), enabled=False, db_path=tmp_path / "x.sqlite3")
    assert collector.run_once(cfg) == {}
