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
    batch_size: int = 50
    every_hours: float = 8.0


@dataclass(frozen=True)
class CollectorConfig:
    """Поток новинок: листаем, пока не встретили known_streak известных подряд."""

    max_pages: int = 3
    known_streak: int = 25
    max_details_per_run: int = 100
    refresh_per_run: int = 5
    inventory_max_details: int = 3000
    inventory_max_pages: int = 25
    new_every_seconds: int = 600
    views_max_per_run: int = 2000


@dataclass(frozen=True)
class ClassifierConfig:
    """Временные стартовые пороги до калибровки на 200–300 метках админа."""

    accept: float = 0.75
    reject: float = 0.45
    threshold_version: str = "start-1"


@dataclass(frozen=True)
class OutlierConfig:
    """Аномальные цены: медиана ± k·MAD; явные выбросы уходят из статистики."""

    k: float = 3.5
    borderline_ratio: float = 0.7
    min_group_size: int = 8
    window_days: int = 45
    min_price_kzt: int = 1000


@dataclass(frozen=True)
class AuditConfig:
    """Доля случайного аудита accepted/rejected (0..1)."""

    ratio: float = 0.015


@dataclass(frozen=True)
class ArchiveConfig:
    """Перенос закрытых объявлений из Live в архивную базу."""

    enabled: bool = True
    after_days: int = 45
    path: str = "data/analytics_archive.sqlite3"


@dataclass(frozen=True)
class LifecycleConfig:
    """Склейка перевыкладок и определение причины снятия."""

    relist_window_days: int = 30
    title_similarity: float = 0.7
    expired_window_days: int = 2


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
    classifier: ClassifierConfig = ClassifierConfig()
    outliers: OutlierConfig = OutlierConfig()
    audit: AuditConfig = AuditConfig()
    archive: ArchiveConfig = ArchiveConfig()
    lifecycle: LifecycleConfig = LifecycleConfig()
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
    raw_classifier = raw.get("classifier") or {}
    raw_outliers = raw.get("outliers") or {}
    raw_audit = raw.get("audit") or {}
    raw_archive = raw.get("archive") or {}
    raw_lifecycle = raw.get("lifecycle") or {}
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
            batch_size=max(1, int(raw_views.get("batch_size", 50))),
            every_hours=max(0.1, float(raw_views.get("every_hours", 8.0))),
        ),
        collector=CollectorConfig(
            max_pages=max(1, int(raw_collector.get("max_pages", 3))),
            known_streak=max(1, int(raw_collector.get("known_streak", 25))),
            max_details_per_run=max(1, int(raw_collector.get("max_details_per_run", 100))),
            refresh_per_run=max(0, int(raw_collector.get("refresh_per_run", 5))),
            inventory_max_details=max(0, int(raw_collector.get("inventory_max_details", 3000))),
            inventory_max_pages=max(1, int(raw_collector.get("inventory_max_pages", 25))),
            new_every_seconds=max(60, int(raw_collector.get("new_every_seconds", 600))),
            views_max_per_run=max(1, int(raw_collector.get("views_max_per_run", 2000))),
        ),
        classifier=ClassifierConfig(
            accept=float(raw_classifier.get("accept", 0.75)),
            reject=float(raw_classifier.get("reject", 0.45)),
            threshold_version=str(raw_classifier.get("threshold_version", "start-1")),
        ),
        outliers=OutlierConfig(
            k=max(0.5, float(raw_outliers.get("k", 3.5))),
            borderline_ratio=max(0.1, min(1.0, float(raw_outliers.get("borderline_ratio", 0.7)))),
            min_group_size=max(3, int(raw_outliers.get("min_group_size", 8))),
            window_days=max(1, int(raw_outliers.get("window_days", 45))),
            min_price_kzt=max(0, int(raw_outliers.get("min_price_kzt", 1000))),
        ),
        audit=AuditConfig(ratio=max(0.0, min(1.0, float(raw_audit.get("ratio", 0.015))))),
        archive=ArchiveConfig(
            enabled=bool(raw_archive.get("enabled", True)),
            after_days=max(1, int(raw_archive.get("after_days", 45))),
            path=str(raw_archive.get("path") or "data/analytics_archive.sqlite3"),
        ),
        lifecycle=LifecycleConfig(
            relist_window_days=max(1, int(raw_lifecycle.get("relist_window_days", 30))),
            title_similarity=max(0.1, min(1.0, float(raw_lifecycle.get("title_similarity", 0.7)))),
            expired_window_days=max(1, int(raw_lifecycle.get("expired_window_days", 2))),
        ),
        categories=_categories(raw.get("categories")),
    )
