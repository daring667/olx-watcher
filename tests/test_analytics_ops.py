"""Тесты эксплуатации аналитики: healthcheck и бэкап."""
import dataclasses
import sqlite3
import sys
import time
from pathlib import Path

from analytics import config
from analytics.store import Store

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "deploy"))
import backup  # noqa: E402
import healthcheck  # noqa: E402


def ad(ad_id, status="active"):
    return {
        "id": ad_id,
        "url": f"https://www.olx.kz/d/obyavlenie/x-ID{ad_id}.html",
        "title": "Видеокарта",
        "description": "",
        "category": {"id": 458},
        "params": [{"key": "price", "value": {"value": 100000, "currency": "KZT"}}],
        "location": {},
        "user": {"id": 1, "name": "Продавец"},
        "business": False,
        "created_time": "2026-12-01T10:00:00+05:00",
        "last_refresh_time": "2026-12-07T10:00:00+05:00",
        "valid_to_time": "2026-12-31T10:00:00+05:00",
        "status": status,
    }


def analytics_config(path):
    return dataclasses.replace(
        config.AnalyticsConfig(),
        enabled=True,
        db_path=path,
        collector=config.CollectorConfig(new_every_seconds=600),
    )


def test_analytics_healthcheck_reports_missing_and_stale(tmp_path):
    path = tmp_path / "analytics.sqlite3"
    cfg = analytics_config(path)

    assert "не создана" in healthcheck.analytics_problems(cfg)[0]

    with Store(path) as database:
        database.upsert_ad(ad(1), now=time.time() - 7200)
    problems = healthcheck.analytics_problems(cfg)
    assert any("сбор не обновлялся" in problem for problem in problems)

    with Store(path) as database:
        database.upsert_ad(ad(1), now=time.time())
    assert healthcheck.analytics_problems(cfg) == []


def test_analytics_healthcheck_reports_olx_blocks(tmp_path):
    path = tmp_path / "analytics.sqlite3"
    cfg = analytics_config(path)
    with Store(path) as database:
        database.upsert_ad(ad(1), now=time.time())
        now = time.time()
        for _ in range(5):
            database.connection.execute(
                "INSERT INTO request_log(ts, service, kind, status, ok) VALUES(?, ?, ?, ?, 0)",
                (now, "analytics", "listing", 403),
            )
        database.connection.commit()

    assert any("403/429" in problem for problem in healthcheck.analytics_problems(cfg))


def test_backup_covers_analytics_database(tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "DESTINATION", tmp_path / "backups")
    source = tmp_path / "analytics.sqlite3"
    connection = sqlite3.connect(source)
    connection.execute("CREATE TABLE sample(value INTEGER)")
    connection.execute("INSERT INTO sample VALUES(1)")
    connection.commit()
    connection.close()

    target = backup.make_backup(source, "analytics")

    assert target.exists()
    assert target.name.startswith("analytics-")
    assert target.stat().st_size > 0
