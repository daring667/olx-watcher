"""Тесты общего бюджета запросов к OLX."""
import sqlite3

import pytest

from analytics import budget, db


def test_acquire_spends_tokens_and_times_out(tmp_path):
    path = tmp_path / "analytics.sqlite3"
    db.init(path)

    assert budget.acquire("test", "page", db_path=path, rate_per_min=600, burst=1) >= 0

    with pytest.raises(budget.BudgetTimeout):
        budget.acquire("test", "page", db_path=path, rate_per_min=600, burst=1, max_wait=0.01)


def test_record_request_writes_log_and_restores_rate(tmp_path):
    path = tmp_path / "analytics.sqlite3"
    db.init(path)
    budget.acquire("test", "page", db_path=path, rate_per_min=600, burst=5)
    budget.penalize("test", "page", status=429, db_path=path)

    budget.record_request("test", "page", status=200, latency_ms=12, db_path=path)

    with db.connect(path) as connection:
        row = connection.execute("SELECT * FROM request_log").fetchone()
        assert row["service"] == "test"
        assert row["kind"] == "page"
        assert row["status"] == 200
        assert row["ok"] == 1
        state = connection.execute(
            "SELECT factor, paused_until FROM rate_budget WHERE name = 'olx'"
        ).fetchone()
        assert 0.25 <= state["factor"] <= 1.0
        assert state["paused_until"] > 0


def test_penalize_grows_pause_and_blocks_acquire(tmp_path):
    path = tmp_path / "analytics.sqlite3"
    db.init(path)
    budget.acquire("test", "page", db_path=path)

    budget.record_request("test", "page", status=403, ok=False, db_path=path)
    first = budget.penalize("test", "page", status=403, db_path=path)
    budget.record_request("test", "page", status=403, ok=False, db_path=path)
    second = budget.penalize("test", "page", status=403, db_path=path)

    assert first == 120
    assert second == 240
    with pytest.raises(budget.BudgetTimeout):
        budget.acquire("test", "page", db_path=path, max_wait=0.01)


def test_database_uses_wal(tmp_path):
    path = tmp_path / "analytics.sqlite3"
    db.init(path)
    with db.connect(path) as connection:
        mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"


def test_read_only_connection_is_query_only(tmp_path):
    path = tmp_path / "analytics.sqlite3"
    db.init(path)
    with db.connect(path, read_only=True) as connection:
        assert connection.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("INSERT INTO meta(key, value) VALUES('x', 'y')")
