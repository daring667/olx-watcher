"""Настройки аналитического контура.

Всё лежит в `config.yaml`, секция `analytics`. По умолчанию контур выключен:
пока `enabled: false`, боевой watcher и публичная лента работают как раньше.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.yaml"

GPU_SEARCH_URL = (
    "https://www.olx.kz/elektronika/kompyutery-i-komplektuyuschie/"
    "komplektuyuschie-i-aksesuary/videokarty/"
)


@dataclass(frozen=True)
class BudgetConfig:
    """Общий лимитер запросов к OLX.

    per_minute — потолок для всего контура; burst — сколько запросов можно
    сделать подряд, не дожидаясь пополнения.
    """

    per_minute: float = 20.0
    burst: float = 5.0


@dataclass(frozen=True)
class PageViewsConfig:
    enabled: bool = True
    batch_size: int = 100
    every_hours: float = 8.0


@dataclass(frozen=True)
class CollectorConfig:
    """Поток новинок: листаем, пока не встретили known_streak известных подряд."""

    max_pages: int = 3
    known_streak: int = 25
    max_details_per_run: int = 100
    new_every_seconds: int = 600
    views_max_per_run: int = 2000


@dataclass(frozen=True)
class CategoryConfig:
    id: str
    name: str
    search_url: str
    enabled: bool = True


def _default_categories() -> tuple[CategoryConfig, ...]:
    return (CategoryConfig(id="gpu", name="Видеокарты", search_url=GPU_SEARCH_URL),)


@dataclass(frozen=True)
class AnalyticsConfig:
    enabled: bool = False
    db_path: Path = ROOT / "data" / "analytics.sqlite3"
    budget: BudgetConfig = BudgetConfig()
    pageviews: PageViewsConfig = PageViewsConfig()
    collector: CollectorConfig = CollectorConfig()
    categories: tuple[CategoryConfig, ...] = _default_categories()


def _categories(raw: object) -> tuple[CategoryConfig, ...]:
    if not isinstance(raw, list) or not raw:
        return _default_categories()
    result = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        category_id = str(item.get("id") or "").strip()
        search_url = str(item.get("search_url") or "").strip()
        if not category_id or not search_url:
            continue
        result.append(
            CategoryConfig(
                id=category_id,
                name=str(item.get("name") or category_id),
                search_url=search_url,
                enabled=bool(item.get("enabled", True)),
            )
        )
    return tuple(result) or _default_categories()


def load(path: Path | None = None) -> AnalyticsConfig:
    """Читает секцию `analytics`; отсутствие файла и секции — значения по умолчанию."""
    config_path = path or CONFIG_PATH
    data: dict = {}
    if config_path.exists():
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        if isinstance(loaded, dict):
            data = loaded

    raw = data.get("analytics") or {}
    if not isinstance(raw, dict):
        raw = {}

    raw_budget = raw.get("budget") or {}
    raw_views = raw.get("pageviews") or {}
    raw_collector = raw.get("collector") or {}
    db_path = raw.get("db_path") or "data/analytics.sqlite3"
    db = Path(db_path)
    if not db.is_absolute():
        db = ROOT / db

    return AnalyticsConfig(
        enabled=bool(raw.get("enabled", False)),
        db_path=db,
        budget=BudgetConfig(
            per_minute=float(raw_budget.get("per_minute", 20.0)),
            burst=float(raw_budget.get("burst", 5.0)),
        ),
        pageviews=PageViewsConfig(
            enabled=bool(raw_views.get("enabled", True)),
            batch_size=max(1, int(raw_views.get("batch_size", 100))),
            every_hours=max(0.1, float(raw_views.get("every_hours", 8.0))),
        ),
        collector=CollectorConfig(
            max_pages=max(1, int(raw_collector.get("max_pages", 3))),
            known_streak=max(1, int(raw_collector.get("known_streak", 25))),
            max_details_per_run=max(1, int(raw_collector.get("max_details_per_run", 100))),
            new_every_seconds=max(60, int(raw_collector.get("new_every_seconds", 600))),
            views_max_per_run=max(1, int(raw_collector.get("views_max_per_run", 2000))),
        ),
        categories=_categories(raw.get("categories")),
    )
