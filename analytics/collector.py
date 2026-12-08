"""Сборщик истории OLX: поток новинок и снимки просмотров.

Этап 2 намеренно не классифицирует объявления. Он копит сырые карточки,
цену и просмотры, чтобы к моменту появления правил и интерфейсов уже была
история, которую нельзя восстановить задним числом.

Запуск вручную:
    .venv/bin/python -m analytics.collector --once
    .venv/bin/python -m analytics.collector --once --views
    .venv/bin/python -m analytics.collector --loop
"""
from __future__ import annotations

import argparse
import logging
import time

from curl_cffi import requests as impersonated

from olx_watcher import olx_session, page_url

from . import budget, config, pageviews
from .listing import extract_refs
from .store import Store

log = logging.getLogger("analytics.collector")

API_OFFER = "https://www.olx.kz/api/v1/offers/{ad_id}/"


def _fetch_offer(session: impersonated.Session, ad_id: str, cfg: config.AnalyticsConfig) -> dict | None:
    """Карточка объявления: цена, параметры, продавец, срок жизни."""
    budget.acquire(
        "analytics", "detail", db_path=cfg.db_path,
        rate_per_min=cfg.budget.per_minute, burst=cfg.budget.burst,
    )
    started = time.monotonic()
    try:
        response = session.get(API_OFFER.format(ad_id=ad_id), timeout=25)
        latency_ms = int((time.monotonic() - started) * 1000)
        budget.record_request(
            "analytics", "detail", status=response.status_code, latency_ms=latency_ms,
            ok=response.status_code < 400, db_path=cfg.db_path,
        )
        if response.status_code >= 400:
            if response.status_code in (403, 429):
                budget.penalize("analytics", "detail", status=response.status_code, db_path=cfg.db_path)
            log.warning("карточка %s: HTTP %s", ad_id, response.status_code)
            return None
        payload = response.json()
        if not isinstance(payload, dict):
            return None
        data = payload.get("data")
        return data if isinstance(data, dict) else None
    except Exception as error:
        budget.record_request(
            "analytics", "detail", ok=False, db_path=cfg.db_path,
            note=f"{type(error).__name__}: {error}"[:300],
        )
        log.warning("карточка %s: %s", ad_id, error)
        return None


def _fetch_page(
    session: impersonated.Session, url: str, cfg: config.AnalyticsConfig
) -> str | None:
    budget.acquire(
        "analytics", "listing", db_path=cfg.db_path,
        rate_per_min=cfg.budget.per_minute, burst=cfg.budget.burst,
    )
    started = time.monotonic()
    try:
        response = session.get(url, timeout=25)
        latency_ms = int((time.monotonic() - started) * 1000)
        budget.record_request(
            "analytics", "listing", status=response.status_code, latency_ms=latency_ms,
            ok=response.status_code < 400, db_path=cfg.db_path,
        )
        if response.status_code >= 400:
            if response.status_code in (403, 429):
                budget.penalize("analytics", "listing", status=response.status_code, db_path=cfg.db_path)
            log.warning("выдача %s: HTTP %s", url, response.status_code)
            return None
        return response.text
    except Exception as error:
        budget.record_request(
            "analytics", "listing", ok=False, db_path=cfg.db_path,
            note=f"{type(error).__name__}: {error}"[:300],
        )
        log.warning("выдача %s: %s", url, error)
        return None


def collect_new(
    store: Store,
    cfg: config.AnalyticsConfig,
    category: config.CategoryConfig,
    session: impersonated.Session,
) -> dict[str, int]:
    """Инкрементальный поток: стоп после `known_streak` известных подряд.

    Это главный предохранитель бюджета. В обычном цикле хватает 1–3 страниц,
    а не 25: новые объявления идут первыми, старые быстро дают серию известных.
    """
    known = store.known_ids()
    stats = {"pages": 0, "seen": 0, "new": 0, "updated": 0, "details": 0, "stopped_by": 0}
    streak = 0
    new_ids: list[str] = []

    for page_number in range(1, cfg.collector.max_pages + 1):
        url = page_url(category.search_url, page_number)
        html = _fetch_page(session, url, cfg)
        if html is None:
            break
        stats["pages"] += 1
        listings = extract_refs(html, url)
        if not listings:
            break
        for listing in listings:
            stats["seen"] += 1
            if listing.ad_id in known:
                streak += 1
            else:
                streak = 0
                new_ids.append(listing.ad_id)
            if streak >= cfg.collector.known_streak:
                stats["stopped_by"] = 1
                break
        if streak >= cfg.collector.known_streak:
            break

    for ad_id in new_ids:
        if stats["details"] >= cfg.collector.max_details_per_run:
            break
        ad = _fetch_offer(session, ad_id, cfg)
        if not ad:
            continue
        is_new, changed = store.upsert_ad(ad)
        stats["details"] += 1
        if is_new:
            stats["new"] += 1
        elif changed:
            stats["updated"] += 1
    return stats


def collect_views(
    store: Store,
    cfg: config.AnalyticsConfig,
    session: impersonated.Session | None = None,
) -> dict[str, int]:
    """Снимает просмотры по активным объявлениям, начиная с самых давних."""
    if not cfg.pageviews.enabled:
        return {"ads": 0, "updated": 0}
    ids = store.active_ad_ids(cfg.collector.views_max_per_run)
    if not ids:
        return {"ads": 0, "updated": 0}
    result = pageviews.fetch(
        ids,
        session=session,
        db_path=cfg.db_path,
        batch_size=cfg.pageviews.batch_size,
        rate_per_min=cfg.budget.per_minute,
        burst=cfg.budget.burst,
    )
    updated = 0
    for ad_id, views in result.views.items():
        if views is None:
            # Объявление удалено или статистика недоступна — пустой снимок
            # только испортит прирост, поэтому не пишем.
            continue
        store.record_views(ad_id, views)
        updated += 1
    if result.errors:
        log.warning("просмотры: %s", "; ".join(result.errors[:3]))
    return {"ads": len(ids), "updated": updated}


def run_once(cfg: config.AnalyticsConfig, with_views: bool = True) -> dict[str, dict[str, int]]:
    if not cfg.enabled:
        log.warning("analytics.enabled=false — сбор не запускаю")
        return {}
    session = olx_session()
    report: dict[str, dict[str, int]] = {}
    with Store(cfg.db_path) as store:
        for category in cfg.categories:
            if not category.enabled:
                continue
            report[category.id] = collect_new(store, cfg, category, session)
        if with_views:
            report["views"] = collect_views(store, cfg, session)
        report["total"] = store.counts()
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Сборщик истории OLX")
    parser.add_argument("--once", action="store_true", help="один проход и выход")
    parser.add_argument("--loop", action="store_true", help="работать постоянно")
    parser.add_argument("--views", action="store_true", help="только просмотры")
    parser.add_argument("--no-views", action="store_true", help="без просмотров")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg = config.load()
    if not cfg.enabled:
        log.error("analytics.enabled=false: включите контур в config.yaml")
        return 2

    if args.views:
        with Store(cfg.db_path) as store:
            log.info("просмотры: %s", collect_views(store, cfg))
        return 0

    if args.once or not args.loop:
        report = run_once(cfg, with_views=not args.no_views)
        log.info("проход: %s", report)
        return 0

    last_views = 0.0
    while True:
        report = run_once(cfg, with_views=False)
        log.info("новинки: %s", report)
        if cfg.pageviews.enabled and time.time() - last_views >= cfg.pageviews.every_hours * 3600:
            with Store(cfg.db_path) as store:
                log.info("просмотры: %s", collect_views(store, cfg))
            last_views = time.time()
        time.sleep(cfg.collector.new_every_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
