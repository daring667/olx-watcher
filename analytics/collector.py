"""Сборщик истории OLX: поток новинок, обновление карточек, классификация и просмотры.

Запуск вручную:
    .venv/bin/python -m analytics.collector --once
    .venv/bin/python -m analytics.collector --once --views
    .venv/bin/python -m analytics.collector --reclassify
    .venv/bin/python -m analytics.collector --loop
"""
from __future__ import annotations

import argparse
import logging
import time
from pathlib import Path

from curl_cffi import requests as impersonated

from olx_watcher import olx_session, page_url

from . import aggregate, budget, classify, config, multilots, pageviews
from . import model as shadow_model
from .db import get_meta, set_meta
from .listing import extract_refs
from .store import Store, subcategory

log = logging.getLogger("analytics.collector")

API_OFFER = "https://www.olx.kz/api/v1/offers/{ad_id}/"
GONE = object()

_SHADOW_CACHE: dict = {"mtime": None, "artifact": None}


def _shadow_prediction(text: str) -> tuple[str, float] | None:
    try:
        mtime = shadow_model.MODEL_PATH.stat().st_mtime
    except OSError:
        return None
    if _SHADOW_CACHE["mtime"] != mtime:
        _SHADOW_CACHE["artifact"] = shadow_model.load()
        _SHADOW_CACHE["mtime"] = mtime
    artifact = _SHADOW_CACHE["artifact"]
    if artifact is None:
        return None
    return shadow_model.predict(artifact, text)


def _fetch_offer(
    session: impersonated.Session, ad_id: str, cfg: config.AnalyticsConfig
) -> dict | object | None:
    """Карточка объявления: цена, параметры, продавец, срок жизни.

    Возвращает dict при успехе, GONE на 404/410 и None при прочих ошибках.
    """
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
        if response.status_code in (404, 410):
            log.warning("карточка %s: HTTP %s", ad_id, response.status_code)
            return GONE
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


def _handle_multilot(
    store: Store,
    ad: dict,
    clf: classify.Classification,
    *,
    now: float | None = None,
) -> dict:
    """Разбирает прайс-лот в дочерние карточки; родителя помечает `lot`."""
    stamp = time.time() if now is None else now
    ad_id = str(ad.get("id") or ad.get("ad_id") or "")
    items, skipped = multilots.parse_items(ad.get("description"))
    if not multilots.is_multi(items):
        return {"handled": False, "parsed": 0, "skipped": skipped, "full": False}

    parent = store.connection.execute(
        "SELECT url, subcategory, category_id, region, city, district, seller_id, seller_name, business FROM ads WHERE ad_id = ?",
        (ad_id,),
    ).fetchone()

    for index, item in enumerate(items, start=1):
        child_id = f"{ad_id}#{index}"
        store.connection.execute(
            """
            INSERT INTO ads(
                ad_id, url, title, description, subcategory, category_id,
                price, currency, price_kind, region, city, district,
                seller_id, seller_name, business, status,
                first_seen, last_seen, last_detail_at, raw_json
            ) VALUES(?, ?, ?, ?, ?, ?, ?, 'KZT', 'fixed', ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)
            ON CONFLICT(ad_id) DO UPDATE SET
                title = excluded.title, description = excluded.description,
                price = excluded.price, last_seen = excluded.last_seen
            """,
            (
                child_id,
                parent["url"] if parent else None,
                item.title, item.title,
                parent["subcategory"] if parent else None,
                parent["category_id"] if parent else None,
                item.price,
                parent["region"] if parent else None,
                parent["city"] if parent else None,
                parent["district"] if parent else None,
                parent["seller_id"] if parent else None,
                parent["seller_name"] if parent else None,
                parent["business"] if parent else 0,
                stamp, stamp, stamp,
                '{"parsed_from": "' + ad_id + '", "line": ' + __import__("json").dumps(item.title, ensure_ascii=False) + "}",
            ),
        )
        store.apply_classification(child_id, item.classification, now=stamp)
        store.connection.execute(
            """
            INSERT INTO ad_snapshots(ad_id, ts, price, currency, price_kind, status, note)
            VALUES(?, ?, ?, 'KZT', 'fixed', 'active', 'parsed')
            ON CONFLICT DO NOTHING
            """,
            (child_id, stamp, item.price),
        )
        store.connection.commit()

    if clf.decision != "rejected":
        store.connection.execute(
            "UPDATE ads SET decision='disputed', decision_reason='lot', in_stats=0 WHERE ad_id = ?",
            (ad_id,),
        )
        store.connection.commit()

    full = skipped == 0
    if full:
        store.connection.execute(
            "DELETE FROM review_queue WHERE ad_id = ? AND status='open' AND source='disputed'",
            (ad_id,),
        )
        store.connection.commit()
    return {"handled": True, "parsed": len(items), "skipped": skipped, "full": full}


def process_ad_record(
    store: Store,
    cfg: config.AnalyticsConfig,
    ad: dict,
    *,
    now: float | None = None,
) -> str:
    """Классифицирует объявление, склеивает life_id, обновляет lifecycle и очередь."""
    ad_id = str(ad["id"])
    clf = classify.classify(
        ad.get("title"),
        ad.get("description"),
        subcategory(ad),
        accept=float(get_meta(store.connection, "threshold_accept", str(cfg.classifier.accept))),
        reject=float(get_meta(store.connection, "threshold_reject", str(cfg.classifier.reject))),
        threshold_version=get_meta(store.connection, "threshold_version", cfg.classifier.threshold_version),
    )
    store.apply_classification(ad_id, clf, now=now)

    # Теневая модель: только служебные колонки, решение правил не трогаем.
    shadow = _shadow_prediction(f"{ad.get('title') or ''} {ad.get('description') or ''}")
    if shadow is not None:
        store.update_shadow(ad_id, shadow[0], shadow[1], now=now)

    # Лот с прайсом в описании: позиции разбираем в дочерние карточки.
    multi = _handle_multilot(store, ad, clf, now=now)
    aggregate.link_life(store, ad_id, cfg.lifecycle)
    aggregate.update_status_lifecycle(store, ad_id, cfg.lifecycle, now=now)

    if multi["handled"]:
        if not multi["full"]:
            store.enqueue_review(
                ad_id, source="disputed", reason="lot", priority=1, is_audit=0, now=now,
            )
        return "disputed"
    if clf.decision == "disputed":
        priority = 1 if clf.reason in ("multiple_items", "lot") else 3
        store.enqueue_review(
            ad_id, source="disputed", reason=clf.reason, priority=priority, is_audit=0, now=now,
        )
    elif clf.decision in ("accepted", "rejected") and aggregate.should_audit(ad_id, cfg.audit.ratio, now=now):
        store.enqueue_review(
            ad_id, source="audit", reason=f"audit:{clf.decision}", priority=10, is_audit=1, now=now,
        )
    return clf.decision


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
    stats = {
        "pages": 0, "seen": 0, "new": 0, "updated": 0,
        "details": 0, "stopped_by": 0, "accepted": 0, "disputed": 0, "rejected": 0,
    }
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
        if not isinstance(ad, dict):
            continue
        is_new, changed = store.upsert_ad(ad)
        stats["details"] += 1
        if is_new:
            stats["new"] += 1
        elif changed:
            stats["updated"] += 1
        decision = process_ad_record(store, cfg, ad)
        stats[decision] = stats.get(decision, 0) + 1
    return stats


def collect_refresh(
    store: Store,
    cfg: config.AnalyticsConfig,
    session: impersonated.Session,
) -> dict[str, int]:
    """Плановое обновление самых давних активных карточек: цена и снятие."""
    ids = store.refresh_ad_ids(cfg.collector.refresh_per_run)
    stats = {"checked": 0, "changed": 0, "gone": 0}
    for ad_id in ids:
        ad = _fetch_offer(session, ad_id, cfg)
        if ad is GONE:
            aggregate.mark_gone(store, ad_id, cfg.lifecycle)
            stats["checked"] += 1
            stats["gone"] += 1
            continue
        if not isinstance(ad, dict):
            continue
        stats["checked"] += 1
        _, changed = store.upsert_ad(ad)
        if changed:
            stats["changed"] += 1
            process_ad_record(store, cfg, ad)
        else:
            aggregate.update_status_lifecycle(store, ad_id, cfg.lifecycle)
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
            continue
        store.record_views(ad_id, views)
        updated += 1
    if result.errors:
        log.warning("просмотры: %s", "; ".join(result.errors[:3]))
    return {"ads": len(ids), "updated": updated}


def reclassify_all(store: Store, cfg: config.AnalyticsConfig) -> dict[str, int]:
    """Пересчитывает классификацию, life_id и выбросы по уже собранной базе."""
    rows = store.connection.execute(
        """
        SELECT ad_id, title, description, subcategory, status, valid_to
        FROM ads ORDER BY first_seen ASC
        """
    ).fetchall()
    counts = {"total": len(rows), "accepted": 0, "disputed": 0, "rejected": 0, "parsed_children": 0}
    for row in rows:
        ad_id = row["ad_id"]
        if "#" in ad_id:
            continue  # дочерние позиции лотов не переразмечаем как родителей
        ad = {
            "id": ad_id,
            "title": row["title"],
            "description": row["description"],
            "params": [{"key": "subcategory", "value": {"key": row["subcategory"]}}],
        }
        before = store.connection.execute(
            "SELECT COUNT(*) FROM ads WHERE ad_id LIKE ?", (ad_id + "#%",)
        ).fetchone()[0]
        decision = process_ad_record(store, cfg, ad)
        after = store.connection.execute(
            "SELECT COUNT(*) FROM ads WHERE ad_id LIKE ?", (ad_id + "#%",)
        ).fetchone()[0]
        counts["parsed_children"] += max(0, after - before)
        counts[decision] = counts.get(decision, 0) + 1
    outliers = aggregate.recompute_outliers(store, cfg.outliers)
    counts["outliers"] = outliers["outliers"]
    counts["borderline"] = outliers["borderline"]
    return counts


def effective_cfg(store: Store, cfg: config.AnalyticsConfig) -> config.AnalyticsConfig:
    """Конфиг сборщика с runtime-настройками из meta (страница настроек панели).

    Так тонкие настройки времени/объёмов меняются без правки `config.yaml`
    (рабочее дерево остаётся чистым для деплоя) и без перезапуска сервиса.
    """
    import dataclasses

    def _int(key: str, default: int) -> int:
        raw = get_meta(store.connection, key)
        try:
            return int(float(raw)) if raw is not None else default
        except ValueError:
            return default

    def _float(key: str, default: float) -> float:
        raw = get_meta(store.connection, key)
        try:
            return float(raw) if raw is not None else default
        except ValueError:
            return default

    return dataclasses.replace(
        cfg,
        collector=config.CollectorConfig(
            max_pages=max(1, _int("new_max_pages", cfg.collector.max_pages)),
            known_streak=cfg.collector.known_streak,
            max_details_per_run=max(1, _int("new_max_details_per_run", cfg.collector.max_details_per_run)),
            refresh_per_run=max(0, _int("refresh_per_run", cfg.collector.refresh_per_run)),
            inventory_max_details=cfg.collector.inventory_max_details,
            inventory_max_pages=cfg.collector.inventory_max_pages,
            new_every_seconds=max(60, _int("collect_interval_seconds", cfg.collector.new_every_seconds)),
            views_max_per_run=max(1, _int("views_max_per_run", cfg.collector.views_max_per_run)),
        ),
        pageviews=config.PageViewsConfig(
            enabled=cfg.pageviews.enabled,
            batch_size=cfg.pageviews.batch_size,
            every_hours=max(0.5, _float("views_every_hours", cfg.pageviews.every_hours)),
        ),
    )


def archive_db_path(cfg: config.AnalyticsConfig):
    path = cfg.archive.path
    if not path:
        return cfg.db_path.with_name("analytics_archive.sqlite3")
    p = Path(path)
    return p if p.is_absolute() else config.ROOT / p


def maybe_archive(store: Store, cfg: config.AnalyticsConfig, archive_path) -> dict[str, int]:
    """Архивация не чаще раза в сутки (отметка в meta)."""
    today = str(int(time.time() // 86400))
    if get_meta(store.connection, "last_archive_day") == today:
        return {"archived": 0, "snapshots": 0, "views": 0, "skipped": 1}
    result = aggregate.archive_old(
        store, archive_path, after_days=cfg.archive.after_days,
    )
    set_meta(store.connection, "last_archive_day", today)
    store.connection.commit()
    return result


def run_once(cfg: config.AnalyticsConfig, with_views: bool = True) -> dict[str, dict[str, int]]:
    if not cfg.enabled:
        log.warning("analytics.enabled=false — сбор не запускаю")
        return {}
    session = olx_session()
    report: dict[str, dict[str, int]] = {}
    archive_path = archive_db_path(cfg)
    with Store(cfg.db_path) as store:
        cfg = effective_cfg(store, cfg)
        for category in cfg.categories:
            if not category.enabled:
                continue
            report[category.id] = collect_new(store, cfg, category, session)
        if cfg.collector.refresh_per_run > 0:
            report["refresh"] = collect_refresh(store, cfg, session)
        report["outliers"] = aggregate.recompute_outliers(store, cfg.outliers)
        report["daily"] = {"rows": aggregate.build_daily_recent(store, 2)}
        if cfg.archive.enabled:
            report["archive"] = maybe_archive(store, cfg, archive_path)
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
    parser.add_argument("--reclassify", action="store_true", help="пересчитать классификацию и выбросы по базе")
    parser.add_argument("--aggregate", action="store_true", help="перестроить дневные агрегаты за 30 дней")
    parser.add_argument("--archive", action="store_true", help="принудительно перенести закрытые объявления в архив")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg = config.load()
    if args.reclassify:
        with Store(cfg.db_path) as store:
            log.info("переклассификация: %s", reclassify_all(store, cfg))
        return 0

    if args.aggregate:
        with Store(cfg.db_path) as store:
            rows = aggregate.build_daily_recent(store, 30)
            log.info("агрегаты: строк=%s", rows)
        return 0

    if args.archive:
        with Store(cfg.db_path) as store:
            result = aggregate.archive_old(
                store, archive_db_path(cfg), after_days=cfg.archive.after_days,
            )
            log.info("архив: %s", result)
        return 0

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
        # Конфиг и runtime-настройки перечитываются каждую итерацию:
        # правки в панели применяются без перезапуска сервиса.
        cfg = config.load()
        with Store(cfg.db_path) as store:
            cfg = effective_cfg(store, cfg)
        report = run_once(cfg, with_views=False)
        log.info("новинки: %s", report)
        if cfg.pageviews.enabled and time.time() - last_views >= cfg.pageviews.every_hours * 3600:
            with Store(cfg.db_path) as store:
                log.info("просмотры: %s", collect_views(store, cfg))
            last_views = time.time()
        time.sleep(cfg.collector.new_every_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
