"""Суточная инвентаризация: обход срезами против лимита OLX в 1000 объявлений.

Категория больше 900 объявлений режется по регионам (сегменты `/alm/`, `/kar/`, …).
Для каждого среза листаем все страницы, собираем `ad_id`, качаем карточки новых
и — при полном покрытии — помечаем исчезнувшие активные как снятые (`mark_gone`).
Запускается отдельным systemd-таймером, чтобы не тормозить поток новинок.

Запуск вручную:
    .venv/bin/python -m analytics.inventory --once
    .venv/bin/python -m analytics.inventory --once --category gpu
"""
from __future__ import annotations

import argparse
import logging
import re
import time

from bs4 import BeautifulSoup
from curl_cffi import requests as impersonated

from olx_watcher import olx_session, page_url

from . import aggregate, collector, config
from .listing import extract_refs
from .store import Store

log = logging.getLogger("analytics.inventory")

REGION_SLUGS = (
    "alm", "akm", "kar", "uko", "vko", "pav", "kus", "akt",
    "sko", "man", "zko", "atr", "zhm", "kyz", "astana", "alma-ata",
)
SLICE_CAP = 900

# Категория сборщика → (подкатегории OLX, префиксы group_key классификатора)
CATEGORY_MATCH = {
    "gpu": ({"videokarty"}, ("gpu/",)),
    "cpu": ({"protsessory"}, ("cpu/",)),
    "mb": ({"materinskie-platy"}, ("mb/",)),
    "ram": ({"moduli-pamyati"}, ("ram/",)),
    "storage": ({"zhestkie-diski"}, ("storage/", "ssd/", "hdd/")),
    "psu": ({"bloki-pitaniya"}, ("psu/",)),
    "case": ({"korpusa"}, ("case/",)),
    "monitor": ({"monitory"}, ("monitor/",)),
    "cooling": (set(), ("cooling/",)),
}


def parse_total(html: str) -> int | None:
    """Оценка числа объявлений в выдаче; `более 1 000` трактуем как 1001 (потолок OLX)."""
    soup = BeautifulSoup(html, "html.parser")
    node = soup.select_one('[data-testid="total-count"], [data-testid="listing-count-msg"]')
    if node is None:
        return None
    text = node.get_text(" ", strip=True)
    digits = re.sub(r"\D", "", text)
    if not digits:
        return None
    value = int(digits)
    if "более" in text.lower():
        return max(value, 1001)
    return value


def sweep_slice(
    store: Store,
    cfg: config.AnalyticsConfig,
    session: impersonated.Session,
    category: config.CategoryConfig,
    slice_url: str,
    first_html: str | None = None,
) -> tuple[set[str], bool, int | None]:
    """Листает один срез до конца; возвращает (ids, complete, estimated_total)."""
    seen: set[str] = set()
    estimated: int | None = None
    complete = False
    max_pages = cfg.collector.inventory_max_pages

    for page_number in range(1, max_pages + 1):
        if page_number == 1 and first_html is not None:
            html = first_html
        else:
            html = collector._fetch_page(session, page_url(slice_url, page_number), cfg)
        if html is None:
            break
        if page_number == 1:
            estimated = parse_total(html)
        refs = extract_refs(html, slice_url)
        if not refs:
            complete = True
            break
        seen.update(ref.ad_id for ref in refs)
        if estimated is not None and estimated <= SLICE_CAP and len(seen) >= estimated:
            complete = True
            break
    else:
        complete = estimated is not None and estimated <= SLICE_CAP

    store.connection.execute(
        """
        INSERT INTO crawl_slices(category_id, slice_url, estimated_total, seen_n, complete, created_at)
        VALUES(?, ?, ?, ?, ?, ?)
        """,
        (category.id, slice_url, estimated, len(seen), 1 if complete else 0, time.time()),
    )
    store.connection.commit()
    return seen, complete, estimated


def _category_ads(store: Store, category_id: str) -> list[str]:
    subcategories, prefixes = CATEGORY_MATCH.get(category_id, (set(), ()))
    rows = store.connection.execute(
        "SELECT ad_id, subcategory, group_key FROM ads WHERE status='active'"
    ).fetchall()
    result = []
    for row in rows:
        if row["subcategory"] in subcategories:
            result.append(row["ad_id"])
        elif row["group_key"] and any(row["group_key"].startswith(p) for p in prefixes):
            result.append(row["ad_id"])
    return result


def collect_category(
    store: Store,
    cfg: config.AnalyticsConfig,
    category: config.CategoryConfig,
    session: impersonated.Session,
) -> dict[str, int]:
    started = time.time()
    cursor = store.connection.execute(
        "INSERT INTO crawl_runs(category_id, started_at) VALUES(?, ?)",
        (category.id, started),
    )
    run_id = cursor.lastrowid
    store.connection.commit()

    base_html = collector._fetch_page(session, category.search_url, cfg)
    base_total = parse_total(base_html) if base_html else None
    if base_total is not None and base_total <= SLICE_CAP:
        slices = [category.search_url]
        first_pages = {category.search_url: base_html}
    else:
        slices = [category.search_url.rstrip("/") + f"/{slug}/" for slug in REGION_SLUGS]
        first_pages = {}

    seen: set[str] = set()
    all_complete = True
    for slice_url in slices:
        ids, complete, _est = sweep_slice(
            store, cfg, session, category, slice_url,
            first_html=first_pages.get(slice_url),
        )
        seen.update(ids)
        all_complete = all_complete and complete

    known = store.known_ids()
    new_ids = sorted(seen - known)
    new_n = 0
    for ad_id in new_ids:
        if new_n >= cfg.collector.inventory_max_details:
            break
        ad = collector._fetch_offer(session, ad_id, cfg)
        if not isinstance(ad, dict):
            continue
        store.upsert_ad(ad)
        collector.process_ad_record(store, cfg, ad)
        new_n += 1

    gone_n = 0
    if all_complete:
        for ad_id in _category_ads(store, category.id):
            if ad_id not in seen:
                aggregate.mark_gone(store, ad_id, cfg.lifecycle)
                gone_n += 1
    else:
        log.warning("инвентаризация %s неполная: снятые не помечаем", category.id)

    store.connection.execute(
        """
        UPDATE crawl_runs SET finished_at = ?, seen_n = ?, new_n = ?, gone_n = ?, complete = ?
        WHERE id = ?
        """,
        (time.time(), len(seen), new_n, gone_n, 1 if all_complete else 0, run_id),
    )
    store.connection.commit()
    return {
        "seen": len(seen), "new": new_n, "gone": gone_n,
        "complete": 1 if all_complete else 0,
    }


def run_inventory(cfg: config.AnalyticsConfig, only: str | None = None) -> dict[str, dict[str, int]]:
    if not cfg.enabled:
        log.warning("analytics.enabled=false — инвентаризацию не запускаю")
        return {}
    session = olx_session()
    report: dict[str, dict[str, int]] = {}
    with Store(cfg.db_path) as store:
        for category in cfg.categories:
            if not category.enabled:
                continue
            if only and category.id != only:
                continue
            report[category.id] = collect_category(store, cfg, category, session)
        report["outliers"] = aggregate.recompute_outliers(store, cfg.outliers)
        report["daily"] = {"rows": aggregate.build_daily_recent(store, 2)}
        if cfg.archive.enabled:
            report["archive"] = collector.maybe_archive(
                store, cfg, collector.archive_db_path(cfg))
        report["total"] = store.counts()
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Суточная инвентаризация OLX по срезам")
    parser.add_argument("--once", action="store_true", help="один проход и выход")
    parser.add_argument("--category", help="только одна категория (id из конфига)")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = config.load()
    if not cfg.enabled:
        log.error("analytics.enabled=false: включите контур в config.yaml")
        return 2
    report = run_inventory(cfg, only=args.category)
    log.info("инвентаризация: %s", report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
