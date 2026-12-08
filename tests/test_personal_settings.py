"""Тесты настроек личного режима поиска в админ-панели и olx_watcher."""
from pathlib import Path
import threading
import time

import pytest
import yaml

import dashboard
import olx_watcher

REAL_CONFIG = yaml.safe_load((Path(__file__).resolve().parent.parent / "config.example.yaml")
                             .read_text(encoding="utf-8"))
HEADERS = {"Origin": "http://localhost"}


@pytest.fixture
def settings_panel(tmp_path, monkeypatch):
    path = tmp_path / "personal.sqlite3"
    storage = olx_watcher.Storage(path)
    storage.close()
    monkeypatch.setattr(dashboard, "DB", path)
    monkeypatch.setattr(olx_watcher, "load_config", lambda: dict(REAL_CONFIG))
    client = dashboard.app.test_client()
    client.path = path
    return client


def test_settings_page_opens_with_full_and_minimal_config(settings_panel, monkeypatch):
    resp = settings_panel.get("/gpu/settings")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "Настройки личного поиска" in html
    assert "Частота обновлений" in html
    assert "Песочница" in html

    monkeypatch.setattr(olx_watcher, "load_config", lambda: {"feed": {"price_kzt": 1000}})
    assert settings_panel.get("/gpu/settings").status_code == 200


def test_schedule_save_and_reset(settings_panel):
    resp = settings_panel.post(
        "/gpu/settings/schedule",
        data={
            "poll_interval_seconds": "30",  # зажмётся к минимуму 60
            "max_price_kzt": "95000",
            "max_pages_per_search": "5",
            "page_delay_seconds": "2.5",
            "max_candidates_per_search": "40",
            "missing_cycles_before_gone": "4",
            "daily_summary_time": "20:30",
            "notify_existing_on_first_run": "1",
        },
        headers=HEADERS,
    )
    assert resp.status_code == 302
    storage = olx_watcher.Storage(settings_panel.path)
    try:
        storage.set_setting("override_max_price", "70000")
        settings_panel.post(
            "/gpu/settings/schedule",
            data={
                "poll_interval_seconds": "30",
                "max_price_kzt": "95000",
                "max_pages_per_search": "5",
                "page_delay_seconds": "2.5",
                "max_candidates_per_search": "40",
                "missing_cycles_before_gone": "4",
                "daily_summary_time": "20:30",
                "notify_existing_on_first_run": "1",
            },
            headers=HEADERS,
        )
        cfg = olx_watcher.effective_config(REAL_CONFIG, storage)
        assert cfg["poll_interval_seconds"] == 60
        assert cfg["max_price_kzt"] == 95000
        assert cfg["max_pages_per_search"] == 5
        assert cfg["page_delay_seconds"] == 2.5
        assert cfg["max_candidates_per_search"] == 40
        assert cfg["missing_cycles_before_gone"] == 4
        assert cfg["daily_summary_time"] == "20:30"
        assert cfg["notify_existing_on_first_run"] is True
    finally:
        storage.close()

    assert settings_panel.post("/gpu/settings/schedule/reset", headers=HEADERS).status_code == 302
    storage = olx_watcher.Storage(settings_panel.path)
    try:
        cfg = olx_watcher.effective_config(REAL_CONFIG, storage)
        assert cfg["poll_interval_seconds"] == REAL_CONFIG["poll_interval_seconds"]
        assert cfg["max_price_kzt"] == REAL_CONFIG["max_price_kzt"]
    finally:
        storage.close()


def test_schedule_rejects_bad_input_and_cross_site(settings_panel):
    assert settings_panel.post(
        "/gpu/settings/schedule",
        data={"poll_interval_seconds": "abc"},
        headers=HEADERS,
    ).status_code == 400
    assert settings_panel.post(
        "/gpu/settings/schedule",
        data={
            "poll_interval_seconds": "600",
            "max_price_kzt": "50000",
            "max_pages_per_search": "0",
            "page_delay_seconds": "1.5",
            "max_candidates_per_search": "60",
            "missing_cycles_before_gone": "3",
            "daily_summary_time": "99:99",
        },
        headers=HEADERS,
    ).status_code == 400
    assert settings_panel.post(
        "/gpu/settings/schedule",
        data={"poll_interval_seconds": "600"},
        headers={"Origin": "https://evil.example"},
    ).status_code == 403


def test_pause_and_run_now_wake_wait_loop(settings_panel):
    settings_panel.post("/gpu/settings/toggle-pause", headers=HEADERS)
    storage = olx_watcher.Storage(settings_panel.path)
    try:
        assert storage.setting("watcher_paused") == "1"
    finally:
        storage.close()

    settings_panel.post("/gpu/settings/run-now", headers=HEADERS)
    storage = olx_watcher.Storage(settings_panel.path)
    try:
        assert storage.setting("watcher_paused") == "0"
        assert storage.setting("personal_run_now") == "1"
        stop = threading.Event()
        olx_watcher.wait_next_cycle(storage, stop, time.monotonic())
        assert storage.setting("personal_run_now") == "0"
    finally:
        storage.close()


def test_profile_create_toggle_add_url_save_delete(settings_panel):
    resp = settings_panel.post(
        "/gpu/settings/profile/create",
        data={
            "name": "Ноутбуки",
            "id": "laptops",
            "max_price_kzt": "250000",
            "required_any_keywords": "rtx, gtx",
            "excluded_any_keywords": "сумка, зарядка",
        },
        headers=HEADERS,
    )
    assert resp.status_code == 302
    assert "profile=laptops" in resp.location

    settings_panel.post(
        "/gpu/settings/profile/add-url",
        data={"profile_id": "laptops", "query": "ноутбук rtx", "city": "alma-ata", "price_to": "250000"},
        headers=HEADERS,
    )

    storage = olx_watcher.Storage(settings_panel.path)
    try:
        eff = olx_watcher.effective_config(REAL_CONFIG, storage)
        laptops = next(p for p in eff["profiles"] if p["id"] == "laptops")
        assert laptops["enabled"] is True
        assert any("alma-ata" in u and "created_at" in u for u in laptops["search_urls"])
        # Для не-GPU профиля GPU-стоп-слово «ноутбук» не должно отсеивать ноутбук!
        merged = olx_watcher.merge_profile(eff, laptops)
        listing = olx_watcher.assess(
            olx_watcher.Listing("L1", "https://olx.kz/l1", "Ноутбук ASUS RTX 3050", 210000, "", profile_id="laptops"),
            merged,
        )
        assert olx_watcher.evaluate(listing, merged) == ""

        # Меню профилей в Telegram видит созданный профиль.
        menu = olx_watcher.profiles_menu(storage)
        assert any("laptops" in btn["callback_data"] for row in menu["inline_keyboard"] for btn in row)
    finally:
        storage.close()

    # Редактирование с пустыми обязательными словами — должно пропускать всё в выдаче по цене.
    settings_panel.post(
        "/gpu/settings/profile/save",
        data={
            "profile_id": "laptops",
            "name": "Все ноутбуки",
            "enabled": "1",
            "max_price_kzt": "200000",
            "search_urls": "https://www.olx.kz/elektronika/noutbuki/",
            "required_any_keywords": "",
            "excluded_any_keywords": "на запчасти",
            "models": "ASUS TUF | 150000 | 190000",
        },
        headers=HEADERS,
    )
    storage = olx_watcher.Storage(settings_panel.path)
    try:
        eff = olx_watcher.effective_config(REAL_CONFIG, storage)
        merged = olx_watcher.merge_profile(eff, next(p for p in eff["profiles"] if p["id"] == "laptops"))
        assert olx_watcher.evaluate(
            olx_watcher.Listing("L2", "u", "MacBook Air M1", 190000, "", profile_id="laptops"), merged
        ) == ""
        assert olx_watcher.evaluate(
            olx_watcher.Listing("L3", "u", "MacBook Pro на запчасти", 90000, "", profile_id="laptops"), merged
        ).startswith("комплектующая")
    finally:
        storage.close()

    # Переключение и удаление пользовательского профиля (базовый gpu удалить нельзя).
    settings_panel.post("/gpu/settings/profile/toggle", data={"profile_id": "laptops"}, headers=HEADERS)
    storage = olx_watcher.Storage(settings_panel.path)
    try:
        eff = olx_watcher.effective_config(REAL_CONFIG, storage)
        assert next(p for p in eff["profiles"] if p["id"] == "laptops")["enabled"] is False
    finally:
        storage.close()

    assert settings_panel.post(
        "/gpu/settings/profile/delete", data={"profile_id": "gpu"}, headers=HEADERS
    ).status_code == 400
    assert settings_panel.post(
        "/gpu/settings/profile/delete", data={"profile_id": "laptops"}, headers=HEADERS
    ).status_code == 302


def test_backfill_and_sandbox_from_dashboard(settings_panel):
    storage = olx_watcher.Storage(settings_panel.path)
    try:
        listing = olx_watcher.assess(
            olx_watcher.Listing("ID99", "https://olx.kz/99", "Видеокарта GTX 1660 6GB", 75000, ""),
            REAL_CONFIG,
        )
        storage.add_new(listing, olx_watcher.evaluate(listing, REAL_CONFIG), False, 11660)
        assert storage.connection.execute("SELECT reject_reason FROM ads WHERE ad_id='ID99'").fetchone()[0].startswith("дороже потолка")
    finally:
        storage.close()

    settings_panel.post(
        "/gpu/settings/schedule",
        data={
            "poll_interval_seconds": "1800",
            "max_price_kzt": "80000",
            "max_pages_per_search": "0",
            "page_delay_seconds": "1.5",
            "max_candidates_per_search": "60",
            "missing_cycles_before_gone": "3",
            "daily_summary_time": "21:00",
        },
        headers=HEADERS,
    )
    resp = settings_panel.post("/gpu/settings/backfill", headers=HEADERS)
    assert resp.status_code == 302
    storage = olx_watcher.Storage(settings_panel.path)
    try:
        assert storage.connection.execute("SELECT reject_reason FROM ads WHERE ad_id='ID99'").fetchone()[0] == ""
    finally:
        storage.close()

    sb_ok = settings_panel.post(
        "/gpu/settings/test",
        data={"profile_id": "gpu", "title": "Видеокарта GTX 1660 6GB", "price": "75000", "description": ""},
        headers=HEADERS,
    ).get_data(as_text=True)
    assert "Пройдёт фильтр" in sb_ok

    sb_bad = settings_panel.post(
        "/gpu/settings/test",
        data={"profile_id": "gpu", "title": "Кулер для GTX 1660", "price": "5000", "description": ""},
        headers=HEADERS,
    ).get_data(as_text=True)
    assert "Отсеется" in sb_bad
