"""Постобработка аналитики: ценовые выбросы (MAD), жизненный цикл и аудит."""
from __future__ import annotations

import hashlib
import json
import statistics
import time
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path

from . import db as analytics_db
from .classify import normalize
from .config import LifecycleConfig, OutlierConfig
from .store import Store, parse_iso_ts

ALMATY = timezone(timedelta(hours=5))


# ----------------------------------------------------------------------
# 1. Ценовые выбросы: медиана ± k·MAD по группе (с fallback на категорию)
# ----------------------------------------------------------------------
def robust_z(prices: list[int], price: int) -> float:
    """Робастная z-оценка через MAD (1.4826 * MAD ≈ sigma).

    Если больше половины цен совпадают (MAD == 0), падаем на pstdev.
    """
    if len(prices) < 2:
        return 0.0
    med = statistics.median(prices)
    mad = statistics.median(abs(p - med) for p in prices)
    if mad > 0:
        return round((price - med) / (1.4826 * mad), 3)
    stdev = statistics.pstdev(prices)
    if stdev > 0:
        return round((price - med) / stdev, 3)
    return 0.0


def recompute_outliers(
    store: Store,
    cfg: OutlierConfig,
    *,
    now: float | None = None,
) -> dict[str, int]:
    """Пересчитывает `price_outlier`, `price_z`, `in_stats` по активным `fixed` KZT.

    Явные выбросы (|z| > k) исключаются из статистики автоматически (`in_stats=0`),
    в очередь админа попадает только пограничная зона (0.7*k < |z| <= k).
    """
    stamp = time.time() if now is None else now
    cutoff = stamp - cfg.window_days * 86400

    rows = store.connection.execute(
        """
        SELECT ad_id, group_key, price, currency, price_kind, status,
               decision, intent, last_seen, stats_override
        FROM ads
        """
    ).fetchall()

    eligible: list[dict] = []
    excluded_ids: list[str] = []

    for row in rows:
        override = row["stats_override"]
        if override == 0:
            excluded_ids.append(row["ad_id"])
            continue
        ok = (
            row["decision"] == "accepted"
            and row["status"] == "active"
            and row["price_kind"] in ("fixed", "negotiable")
            and row["currency"] == "KZT"
            and row["price"] is not None
            and row["price"] > cfg.min_price_kzt
            and (row["intent"] or "sell") != "exchange"
            and (row["last_seen"] or 0) >= cutoff
            and bool(row["group_key"])
        )
        if override == 1 and not ok:
            # Ручное включение в статистику: нужна только цена в KZT и группа.
            ok = (
                row["decision"] == "accepted"
                and row["status"] == "active"
                and row["price"] is not None
                and row["price"] > 0
                and row["currency"] in (None, "KZT")
                and (row["intent"] or "sell") != "exchange"
                and bool(row["group_key"])
            )
            if ok:
                item_override = True
            else:
                excluded_ids.append(row["ad_id"])
                continue
        else:
            item_override = override == 1
        if ok:
            item = dict(row)
            item["_override"] = item_override
            eligible.append(item)
        else:
            excluded_ids.append(row["ad_id"])

    if excluded_ids:
        store.connection.executemany(
            "UPDATE ads SET in_stats = 0, price_outlier = 0, price_z = NULL WHERE ad_id = ?",
            [(ad_id,) for ad_id in excluded_ids],
        )

    by_group: dict[str, list[int]] = {}
    by_category: dict[str, list[int]] = {}
    for item in eligible:
        gk = item["group_key"]
        cat = gk.split("/", 1)[0]
        by_group.setdefault(gk, []).append(item["price"])
        if not gk.endswith(("/other", "/multiple")):
            by_category.setdefault(cat, []).append(item["price"])

    stats = {
        "eligible": len(eligible),
        "excluded": len(excluded_ids),
        "outliers": 0,
        "borderline": 0,
    }
    borderline_min = cfg.k * cfg.borderline_ratio
    borderline_ids: list[str] = []
    updates: list[tuple[int, float | None, int, str]] = []

    for item in eligible:
        gk = item["group_key"]
        cat = gk.split("/", 1)[0]
        sample = None
        if not gk.endswith(("/other", "/multiple")) and len(by_group.get(gk, [])) >= cfg.min_group_size:
            sample = by_group[gk]
        elif len(by_category.get(cat, [])) >= cfg.min_group_size:
            sample = by_category[cat]

        if sample is None:
            updates.append((0, None, 1, item["ad_id"]))
            continue

        z = robust_z(sample, item["price"])
        abs_z = abs(z)
        if item.get("_override"):
            # Ручное включение побеждает MAD: флаг выброса виден, но в статистику входит.
            updates.append((1 if abs_z > cfg.k else 0, z, 1, item["ad_id"]))
        elif abs_z > cfg.k:
            updates.append((1, z, 0, item["ad_id"]))
            stats["outliers"] += 1
        else:
            updates.append((0, z, 1, item["ad_id"]))
            if abs_z > borderline_min:
                borderline_ids.append(item["ad_id"])
                stats["borderline"] += 1

    if updates:
        store.connection.executemany(
            "UPDATE ads SET price_outlier = ?, price_z = ?, in_stats = ? WHERE ad_id = ?",
            updates,
        )
    store.connection.commit()

    for ad_id in borderline_ids:
        store.enqueue_review(
            ad_id,
            source="disputed",
            reason="price_borderline",
            priority=5,
            now=stamp,
        )

    return stats


# ----------------------------------------------------------------------
# 2. Жизненный цикл: life_id, перевыкладки, days_on_market, exit_kind
# ----------------------------------------------------------------------
def _ad_start_ts(row) -> float:
    created = parse_iso_ts(row["created_at"])
    if created is not None:
        return created
    return float(row["first_seen"])


def link_life(
    store: Store,
    ad_id: str,
    cfg: LifecycleConfig = LifecycleConfig(),
) -> tuple[str, int, float]:
    """Склеивает перевыкладки в общую `life_id` и пересчитывает `days_on_market`."""
    cur = store.connection.execute(
        """
        SELECT ad_id, seller_id, group_key, title, price, price_kind,
               created_at, first_seen, last_seen, closed_at
        FROM ads WHERE ad_id = ?
        """,
        (ad_id,),
    ).fetchone()
    if cur is None:
        return ad_id, 0, 0.0

    cur_start = _ad_start_ts(cur)
    life_id = ad_id
    relist_count = 0

    gk = cur["group_key"]
    seller_id = cur["seller_id"]
    if seller_id and gk and not gk.endswith(("/other", "/multiple")):
        cur_title = normalize(cur["title"])
        window_start = cur_start - cfg.relist_window_days * 86400
        candidates = store.connection.execute(
            """
            SELECT ad_id, title, price, price_kind, created_at, first_seen, life_id
            FROM ads
            WHERE seller_id = ? AND group_key = ? AND ad_id != ?
              AND first_seen <= ?
            ORDER BY first_seen DESC
            """,
            (seller_id, gk, ad_id, cur["first_seen"]),
        ).fetchall()

        for prev in candidates:
            prev_start = _ad_start_ts(prev)
            if prev_start < window_start or prev_start > cur_start:
                continue
            if cur["first_seen"] == prev["first_seen"] and ad_id < prev["ad_id"]:
                continue
            sim = SequenceMatcher(None, cur_title, normalize(prev["title"])).ratio()
            if sim < cfg.title_similarity:
                continue
            if (
                cur["price_kind"] == "fixed"
                and prev["price_kind"] == "fixed"
                and cur["price"]
                and prev["price"]
            ):
                ratio = abs(cur["price"] - prev["price"]) / prev["price"]
                if ratio > 0.25:
                    continue
            life_id = prev["life_id"] or prev["ad_id"]
            break

    if life_id != ad_id:
        prior = store.connection.execute(
            "SELECT COUNT(*) FROM ads WHERE life_id = ? AND ad_id != ? AND first_seen <= ?",
            (life_id, ad_id, cur["first_seen"]),
        ).fetchone()[0]
        relist_count = max(1, int(prior))

    chain_rows = store.connection.execute(
        "SELECT created_at, first_seen FROM ads WHERE life_id = ? OR ad_id = ?",
        (life_id, life_id),
    ).fetchall()
    starts = [_ad_start_ts(r) for r in chain_rows] + [cur_start]
    chain_start = min(starts)
    end_ts = float(cur["closed_at"] or cur["last_seen"] or cur_start)
    days = round(max(0.0, (end_ts - chain_start) / 86400.0), 2)

    store.connection.execute(
        "UPDATE ads SET life_id = ?, relist_count = ?, days_on_market = ? WHERE ad_id = ?",
        (life_id, relist_count, days, ad_id),
    )
    store.connection.commit()
    return life_id, relist_count, days


def update_status_lifecycle(
    store: Store,
    ad_id: str,
    cfg: LifecycleConfig = LifecycleConfig(),
    *,
    now: float | None = None,
) -> dict[str, object]:
    """Обновляет `exit_kind`, `closed_at`, `sale_price_estimate`, `days_on_market`."""
    stamp = time.time() if now is None else now
    row = store.connection.execute(
        """
        SELECT ad_id, status, valid_to, price, price_kind, currency,
               created_at, first_seen, last_seen, closed_at, life_id
        FROM ads WHERE ad_id = ?
        """,
        (ad_id,),
    ).fetchone()
    if row is None:
        return {}

    life_id = row["life_id"] or ad_id
    chain_rows = store.connection.execute(
        "SELECT created_at, first_seen FROM ads WHERE life_id = ? OR ad_id = ?",
        (life_id, life_id),
    ).fetchall()
    chain_start = min([_ad_start_ts(r) for r in chain_rows] + [_ad_start_ts(row)])

    if row["status"] == "active":
        end_ts = float(row["last_seen"] or stamp)
        days = round(max(0.0, (end_ts - chain_start) / 86400.0), 2)
        store.connection.execute(
            """
            UPDATE ads SET exit_kind = NULL, closed_at = NULL,
                           sale_price_estimate = NULL, days_on_market = ?
            WHERE ad_id = ?
            """,
            (days, ad_id),
        )
        store.connection.commit()
        return {"exit_kind": None, "days_on_market": days, "sale_price_estimate": None}

    closed_ts = float(row["closed_at"] or stamp)
    valid_to_ts = parse_iso_ts(row["valid_to"])
    expired_window = cfg.expired_window_days * 86400

    if valid_to_ts is not None:
        if closed_ts < valid_to_ts - expired_window:
            exit_kind = "sold_proxy"
        elif abs(closed_ts - valid_to_ts) <= expired_window or closed_ts >= valid_to_ts:
            exit_kind = "expired"
        else:
            exit_kind = "deleted"
    elif row["status"] in ("removed", "inactive", "deleted"):
        exit_kind = "deleted"
    else:
        exit_kind = "unknown"

    sale_price_estimate = None
    if exit_kind == "sold_proxy":
        snap = store.connection.execute(
            """
            SELECT price FROM ad_snapshots
            WHERE ad_id = ? AND price_kind = 'fixed' AND currency = 'KZT' AND price > 0
            ORDER BY ts DESC LIMIT 1
            """,
            (ad_id,),
        ).fetchone()
        if snap is not None:
            sale_price_estimate = snap["price"]
        elif row["price_kind"] == "fixed" and row["currency"] == "KZT" and (row["price"] or 0) > 0:
            sale_price_estimate = row["price"]

    days = round(max(0.0, (closed_ts - chain_start) / 86400.0), 2)
    store.connection.execute(
        """
        UPDATE ads SET exit_kind = ?, closed_at = ?, sale_price_estimate = ?,
                       days_on_market = ?, in_stats = 0
        WHERE ad_id = ?
        """,
        (exit_kind, closed_ts, sale_price_estimate, days, ad_id),
    )
    store.connection.commit()
    return {
        "exit_kind": exit_kind,
        "days_on_market": days,
        "sale_price_estimate": sale_price_estimate,
    }


def mark_gone(
    store: Store,
    ad_id: str,
    cfg: LifecycleConfig = LifecycleConfig(),
    *,
    now: float | None = None,
) -> dict[str, object]:
    """Отмечает объявление, вернувшее 404/410 при обновлении."""
    stamp = time.time() if now is None else now
    row = store.connection.execute(
        "SELECT price, currency, price_kind, status FROM ads WHERE ad_id = ?",
        (ad_id,),
    ).fetchone()
    if row is None:
        return {}
    if row["status"] != "removed":
        store.connection.execute(
            "UPDATE ads SET status = 'removed', last_seen = ?, last_detail_at = ? WHERE ad_id = ?",
            (stamp, stamp, ad_id),
        )
        store.connection.execute(
            "INSERT INTO ad_snapshots(ad_id, ts, price, currency, price_kind, status, note) "
            "VALUES(?, ?, ?, ?, ?, 'removed', 'gone')",
            (ad_id, stamp, row["price"], row["currency"], row["price_kind"]),
        )
        store.connection.commit()
    return update_status_lifecycle(store, ad_id, cfg, now=stamp)


# ----------------------------------------------------------------------
# 3. Аудит качества: детерминированная выборка и расчёт метрик
# ----------------------------------------------------------------------
def should_audit(ad_id: str, ratio: float, now: float | None = None) -> bool:
    """Воспроизводимая выборка 1–2% accepted/rejected по хешу (ad_id + день)."""
    if ratio <= 0:
        return False
    if ratio >= 1:
        return True
    day = int((time.time() if now is None else now) // 86400)
    digest = hashlib.blake2b(f"{ad_id}:{day}".encode("utf-8"), digest_size=8).digest()
    fraction = int.from_bytes(digest, "big") / (1 << 64)
    return fraction < ratio


def audit_metrics(connection) -> dict[str, object]:
    """Считает precision accepted, долю ложных rejected и размер очереди."""
    rows = connection.execute(
        "SELECT decision, source, features_json FROM labels"
    ).fetchall()

    accepted_total = 0
    accepted_confirmed = 0
    rejected_total = 0
    false_rejected = 0
    disputed_total = 0

    for row in rows:
        src = row["source"]
        if src == "disputed":
            disputed_total += 1
            continue
        if src != "audit":
            continue
        try:
            features = json.loads(row["features_json"] or "{}")
        except ValueError:
            features = {}
        orig = features.get("classifier_decision")
        if orig == "accepted":
            accepted_total += 1
            if row["decision"] == "accepted":
                accepted_confirmed += 1
        elif orig == "rejected":
            rejected_total += 1
            if row["decision"] == "accepted":
                false_rejected += 1

    queue_rows = connection.execute(
        "SELECT source, COUNT(*) c FROM review_queue WHERE status = 'open' GROUP BY source"
    ).fetchall()
    open_by_source = {r["source"]: r["c"] for r in queue_rows}

    return {
        "open_total": sum(open_by_source.values()),
        "open_disputed": open_by_source.get("disputed", 0),
        "open_audit": open_by_source.get("audit", 0),
        "labels_total": len(rows),
        "disputed_resolved": disputed_total,
        "audit_accepted_total": accepted_total,
        "precision_accepted": round(accepted_confirmed / accepted_total, 4) if accepted_total else None,
        "audit_rejected_total": rejected_total,
        "false_rejected_rate": round(false_rejected / rejected_total, 4) if rejected_total else None,
    }


# ----------------------------------------------------------------------
# 4. Дневные агрегаты рынка (market_daily) — постоянная история для графиков
# ----------------------------------------------------------------------
def _quantile(sorted_values: list[int], q: float) -> int | None:
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return int(sorted_values[0])
    pos = q * (len(sorted_values) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = pos - lo
    return int(round(sorted_values[lo] * (1 - frac) + sorted_values[hi] * frac))


def build_daily(store: Store, day: date) -> int:
    """Пересчитывает строки `market_daily` за один день (Asia/Almaty).

    Строки: точная группа (`group_key`), категория (`cat:<prefix>`) и
    категория×регион. Ценовые квантили считаются по текущим `in_stats`
    объявлениям (исторические дни — приближение v1, дневной пересчёт
    сегодня/вчера даёт точные свежие точки).
    """
    day_start = datetime(day.year, day.month, day.day, tzinfo=ALMATY).timestamp()
    day_end = day_start + 86400

    rows = store.connection.execute(
        """
        SELECT ad_id, group_key, region, status, first_seen, closed_at,
               exit_kind, price, in_stats, price_outlier
        FROM ads
        WHERE group_key IS NOT NULL AND group_key != ''
        """
    ).fetchall()

    views_by_ad: dict[str, tuple[int, int | None]] = {}
    for ad_id, delta_sum, last_views in store.connection.execute(
        """
        SELECT ad_id,
               COALESCE(SUM(views_delta), 0),
               (SELECT views FROM view_snapshots v
                WHERE v.ad_id = s.ad_id AND v.ts < ? ORDER BY v.ts DESC LIMIT 1)
        FROM view_snapshots s
        WHERE s.ts >= ? AND s.ts < ?
        GROUP BY ad_id
        """,
        (day_end, day_start, day_end),
    ).fetchall():
        views_by_ad[ad_id] = (int(delta_sum or 0), last_views)

    def category_of(group_key: str) -> str:
        prefix = group_key.split("/", 1)[0]
        return "storage" if prefix in ("ssd", "hdd") else prefix

    def is_active_on(row, ts_end: float) -> bool:
        if row["first_seen"] > ts_end:
            return False
        return row["closed_at"] is None or row["closed_at"] > ts_end

    def make_row(key: str, region: str, subset) -> tuple:
        active = [r for r in subset if is_active_on(r, day_end)]
        new_n = sum(1 for r in subset if day_start <= r["first_seen"] < day_end)
        closed = [r for r in subset if r["closed_at"] is not None and day_start <= r["closed_at"] < day_end]
        prices = sorted(r["price"] for r in active if r["in_stats"] and r["price"])
        delta = sum(views_by_ad.get(r["ad_id"], (0, None))[0] for r in subset)
        totals = [v[1] for r in subset if (v := views_by_ad.get(r["ad_id"])) and v[1] is not None]
        return (
            day.isoformat(), key, region,
            len(active), new_n, len(closed),
            sum(1 for r in closed if r["exit_kind"] == "sold_proxy"),
            sum(1 for r in closed if r["exit_kind"] == "expired"),
            sum(1 for r in closed if r["exit_kind"] == "deleted"),
            _quantile(prices, 0.5), _quantile(prices, 0.25), _quantile(prices, 0.75),
            int(round(statistics.mean(prices))) if prices else None,
            sum(totals) if totals else None,
            delta if delta or totals else None,
            sum(1 for r in active if r["price_outlier"]),
            sum(1 for r in active if not r["in_stats"]),
        )

    out: list[tuple] = []
    by_group: dict[str, list] = {}
    by_cat: dict[str, list] = {}
    by_cat_region: dict[tuple[str, str], list] = {}
    for row in rows:
        by_group.setdefault(row["group_key"], []).append(row)
        cat = category_of(row["group_key"])
        by_cat.setdefault(cat, []).append(row)
        by_cat_region.setdefault((cat, row["region"] or ""), []).append(row)

    for key, subset in by_group.items():
        out.append(make_row(key, "", subset))
    for cat, subset in by_cat.items():
        out.append(make_row(f"cat:{cat}", "", subset))
    for (cat, region), subset in by_cat_region.items():
        if region:
            out.append(make_row(f"cat:{cat}", region, subset))

    store.connection.executemany(
        """
        INSERT INTO market_daily(
            day, group_key, region, active_n, new_n, closed_n,
            sold_proxy_n, expired_n, deleted_n,
            median_price, p25_price, p75_price, mean_price,
            views_total, views_delta, outliers_n, excluded_n
        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(day, group_key, region) DO UPDATE SET
            active_n = excluded.active_n, new_n = excluded.new_n,
            closed_n = excluded.closed_n, sold_proxy_n = excluded.sold_proxy_n,
            expired_n = excluded.expired_n, deleted_n = excluded.deleted_n,
            median_price = excluded.median_price, p25_price = excluded.p25_price,
            p75_price = excluded.p75_price, mean_price = excluded.mean_price,
            views_total = excluded.views_total, views_delta = excluded.views_delta,
            outliers_n = excluded.outliers_n, excluded_n = excluded.excluded_n
        """,
        out,
    )
    store.connection.commit()
    return len(out)


def build_daily_recent(store: Store, days: int = 2, *, now: float | None = None) -> int:
    """Пересчитывает агрегаты за последние `days` дней включительно с сегодняшним."""
    today = datetime.fromtimestamp(time.time() if now is None else now, tz=ALMATY).date()
    total = 0
    for offset in range(days - 1, -1, -1):
        total += build_daily(store, today - timedelta(days=offset))
    return total


# ----------------------------------------------------------------------
# 5. Архивация: перенос закрытых объявлений из Live в архивную базу
# ----------------------------------------------------------------------
def archive_old(
    store: Store,
    archive_path: str | Path,
    *,
    after_days: int = 45,
    now: float | None = None,
) -> dict[str, int]:
    """Переносит закрытые объявления старше `after_days` в архивную базу.

    Вместе с карточкой переносятся её `ad_snapshots` и `view_snapshots`;
    `labels` и закрытая очередь остаются в Live, `ad_id` — в `archived_ids`.
    """
    stamp = time.time() if now is None else now
    cutoff = stamp - after_days * 86400
    candidates = [
        row[0]
        for row in store.connection.execute(
            """
            SELECT ad_id FROM ads
            WHERE status != 'active'
              AND COALESCE(closed_at, last_seen, first_seen) < ?
              AND ad_id NOT IN (
                  SELECT ad_id FROM review_queue WHERE status = 'open'
              )
            ORDER BY COALESCE(closed_at, last_seen, first_seen) ASC
            """,
            (cutoff,),
        ).fetchall()
    ]
    if not candidates:
        return {"archived": 0, "snapshots": 0, "views": 0}

    archive_path = Path(archive_path)
    analytics_db.init(archive_path)
    placeholders = ", ".join("?" * len(candidates))

    def columns(table: str) -> list[str]:
        return [r[1] for r in store.connection.execute(f"PRAGMA table_info({table})")]

    ads_cols = columns("ads")
    snap_cols = columns("ad_snapshots")
    view_cols = columns("view_snapshots")

    conn = store.connection
    conn.execute("ATTACH DATABASE ? AS archive", (str(archive_path),))
    try:
        conn.execute("BEGIN")
        conn.execute(
            f"INSERT OR IGNORE INTO archive.ads({', '.join(ads_cols)}) "
            f"SELECT {', '.join(ads_cols)} FROM ads WHERE ad_id IN ({placeholders})",
            candidates,
        )
        conn.execute(
            f"INSERT OR IGNORE INTO archive.ad_snapshots({', '.join(snap_cols)}) "
            f"SELECT {', '.join(snap_cols)} FROM ad_snapshots WHERE ad_id IN ({placeholders})",
            candidates,
        )
        conn.execute(
            f"INSERT OR IGNORE INTO archive.view_snapshots({', '.join(view_cols)}) "
            f"SELECT {', '.join(view_cols)} FROM view_snapshots WHERE ad_id IN ({placeholders})",
            candidates,
        )
        conn.execute(
            f"INSERT OR IGNORE INTO archived_ids(ad_id, archived_at) "
            f"SELECT ad_id, ? FROM ads WHERE ad_id IN ({placeholders})",
            [stamp, *candidates],
        )
        snap_n = conn.execute(
            f"SELECT COUNT(*) FROM ad_snapshots WHERE ad_id IN ({placeholders})", candidates
        ).fetchone()[0]
        view_n = conn.execute(
            f"SELECT COUNT(*) FROM view_snapshots WHERE ad_id IN ({placeholders})", candidates
        ).fetchone()[0]
        conn.execute(f"DELETE FROM view_snapshots WHERE ad_id IN ({placeholders})", candidates)
        conn.execute(f"DELETE FROM ad_snapshots WHERE ad_id IN ({placeholders})", candidates)
        conn.execute(f"DELETE FROM ads WHERE ad_id IN ({placeholders})", candidates)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("DETACH DATABASE archive")

    return {"archived": len(candidates), "snapshots": int(snap_n), "views": int(view_n)}
