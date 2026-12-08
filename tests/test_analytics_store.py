"""Тесты записи карточек и просмотров."""
import copy

from analytics import store


def sample_ad(**overrides):
    ad = {
        "id": 123456,
        "url": "https://www.olx.kz/d/obyavlenie/x-IDabc.html",
        "title": "Видеокарта RTX 3060",
        "description": "Новая",
        "category": {"id": 458},
        "params": [
            {"key": "price", "value": {
                "value": 150000, "currency": "KZT", "budget": False, "arranged": False,
            }},
            {"key": "subcategory", "value": {"key": "videokarty", "label": "Видеокарты"}},
        ],
        "location": {
            "city": {"name": "Алматы"},
            "region": {"name": "Алматинская область"},
            "district": {"name": "Ауэзовский район"},
        },
        "user": {"id": 42, "name": "Иван"},
        "business": False,
        "created_time": "2026-12-01T10:00:00+05:00",
        "last_refresh_time": "2026-12-07T10:00:00+05:00",
        "valid_to_time": "2026-12-31T10:00:00+05:00",
        "status": "active",
    }
    ad.update(overrides)
    return ad


def with_price(value, **fields):
    ad = sample_ad()
    ad["params"] = copy.deepcopy(ad["params"])
    ad["params"][0]["value"].update(fields)
    if value is None:
        ad["params"][0]["value"]["value"] = None
    else:
        ad["params"][0]["value"]["value"] = value
    return ad


def test_price_fields():
    assert store.price_fields(with_price(150000)) == (150000, "KZT", "fixed")
    assert store.price_fields(with_price(150000, arranged=True)) == (150000, "KZT", "negotiable")
    assert store.price_fields(with_price(150000, budget=True)) == (150000, "KZT", "negotiable")
    assert store.price_fields(with_price(0)) == (0, "KZT", "free")
    assert store.price_fields(with_price(150000, currency="USD")) == (150000, "USD", "foreign")
    assert store.price_fields(with_price(None)) == (None, "KZT", "unknown")
    assert store.price_fields({}) == (None, None, "unknown")


def test_upsert_new_then_change_makes_snapshots(tmp_path):
    path = tmp_path / "analytics.sqlite3"
    with store.Store(path) as database:
        is_new, changed = database.upsert_ad(sample_ad(), now=100)
        assert (is_new, changed) == (True, True)

        is_new, changed = database.upsert_ad(sample_ad(), now=200)
        assert (is_new, changed) == (False, False)

        is_new, changed = database.upsert_ad(with_price(140000), now=300)
        assert (is_new, changed) == (False, True)

        rows = database.connection.execute(
            "SELECT price, note FROM ad_snapshots ORDER BY ts"
        ).fetchall()
        assert [row["price"] for row in rows] == [150000, 140000]
        assert [row["note"] for row in rows] == ["new", "change"]

        ad = database.connection.execute("SELECT * FROM ads").fetchone()
        assert ad["price"] == 140000
        assert ad["subcategory"] == "videokarty"
        assert ad["city"] == "Алматы"
        assert ad["seller_id"] == "42"


def test_record_views_counts_delta(tmp_path):
    path = tmp_path / "analytics.sqlite3"
    with store.Store(path) as database:
        database.upsert_ad(sample_ad())
        assert database.record_views("123456", 10, now=100) is None
        assert database.record_views("123456", 25, now=200) == 15
        assert database.record_views("123456", 20, now=300) == -5

        rows = database.connection.execute(
            "SELECT views, views_delta FROM view_snapshots ORDER BY ts"
        ).fetchall()
        assert [(row["views"], row["views_delta"]) for row in rows] == [
            (10, None), (25, 15), (20, -5),
        ]


def test_active_ad_ids_prefers_never_measured(tmp_path):
    path = tmp_path / "analytics.sqlite3"
    with store.Store(path) as database:
        database.upsert_ad(sample_ad(id=1))
        database.upsert_ad(sample_ad(id=2))
        database.record_views("1", 5)
        assert database.active_ad_ids(10) == ["2", "1"]
