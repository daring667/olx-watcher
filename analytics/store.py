"""Запись карточек, цены, просмотров, классификации и очереди в SQLite."""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime
from pathlib import Path

from . import db


def parse_iso_ts(value: str | None) -> float | None:
    """Переводит ISO-дату OLX (`2026-12-26T23:47:50+05:00`) в epoch seconds."""
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def price_fields(ad: dict) -> tuple[int | None, str | None, str]:
    """Возвращает (цена, валюта, тип цены).

    В API цена лежит не в верхнем уровне, а в params[key=price].value.
    `budget` — «договорная» без твёрдой цены; `arranged`/`negotiable` —
    цена указана, но возможен торг.
    """
    params = {item.get("key"): item.get("value") for item in ad.get("params") or []}
    value = params.get("price")
    if not isinstance(value, dict):
        return None, None, "unknown"

    amount = value.get("value")
    currency = value.get("currency")
    if amount is None or not isinstance(amount, (int, float)):
        return None, currency, "unknown"
    amount = int(amount)
    if amount <= 0:
        return amount, currency, "free"
    if currency and currency != "KZT":
        return amount, currency, "foreign"
    if value.get("budget"):
        return amount, currency, "budget"
    if value.get("arranged") or value.get("negotiable"):
        return amount, currency, "negotiable"
    return amount, currency, "fixed"


def subcategory(ad: dict) -> str | None:
    for item in ad.get("params") or []:
        if item.get("key") == "subcategory":
            value = item.get("value")
            if isinstance(value, dict):
                return value.get("key")
    return None


def _location(ad: dict, level: str) -> str | None:
    node = (ad.get("location") or {}).get(level) or {}
    return node.get("name") if isinstance(node, dict) else None


def _seller(ad: dict) -> tuple[str | None, str | None]:
    user = ad.get("user") or {}
    if not isinstance(user, dict):
        return None, None
    seller_id = user.get("id")
    return (str(seller_id) if seller_id is not None else None), user.get("name")


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        db.init(self.path)
        self.connection = db.connect(self.path)

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def known_ids(self) -> set[str]:
        rows = self.connection.execute(
            """
            SELECT ad_id FROM ads
            UNION
            SELECT ad_id FROM archived_ids
            """
        ).fetchall()
        return {row["ad_id"] for row in rows}

    def upsert_ad(self, ad: dict, now: float | None = None) -> tuple[bool, bool]:
        """Возвращает (объявление новое, цена или статус изменились)."""
        stamp = time.time() if now is None else now
        ad_id = str(ad["id"])
        previous = self.connection.execute(
            "SELECT price, status FROM ads WHERE ad_id = ?", (ad_id,)
        ).fetchone()

        price, currency, kind = price_fields(ad)
        seller_id, seller_name = _seller(ad)
        category = ad.get("category") or {}
        business = 1 if ad.get("business") else 0

        self.connection.execute(
            """
            INSERT INTO ads(
                ad_id, url, title, description, subcategory, category_id,
                price, currency, price_kind, region, city, district,
                seller_id, seller_name, business, created_at, last_refresh_at,
                valid_to, status, first_seen, last_seen, last_detail_at, raw_json
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ad_id) DO UPDATE SET
                url = excluded.url,
                title = excluded.title,
                description = excluded.description,
                subcategory = excluded.subcategory,
                category_id = excluded.category_id,
                price = excluded.price,
                currency = excluded.currency,
                price_kind = excluded.price_kind,
                region = excluded.region,
                city = excluded.city,
                district = excluded.district,
                seller_id = excluded.seller_id,
                seller_name = excluded.seller_name,
                business = excluded.business,
                created_at = excluded.created_at,
                last_refresh_at = excluded.last_refresh_at,
                valid_to = excluded.valid_to,
                status = excluded.status,
                last_seen = excluded.last_seen,
                last_detail_at = excluded.last_detail_at,
                raw_json = excluded.raw_json
            """,
            (
                ad_id, ad.get("url"), ad.get("title"), ad.get("description"),
                subcategory(ad), category.get("id") if isinstance(category, dict) else None,
                price, currency, kind, _location(ad, "region"), _location(ad, "city"),
                _location(ad, "district"), seller_id, seller_name, business,
                ad.get("created_time"), ad.get("last_refresh_time"), ad.get("valid_to_time"),
                ad.get("status"), stamp, stamp, stamp, json.dumps(ad, ensure_ascii=False),
            ),
        )

        is_new = previous is None
        changed = is_new or previous["price"] != price or previous["status"] != ad.get("status")
        if changed:
            self.connection.execute(
                "INSERT INTO ad_snapshots(ad_id, ts, price, currency, price_kind, status, note) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                (ad_id, stamp, price, currency, kind, ad.get("status"),
                 "new" if is_new else "change"),
            )
        self.connection.commit()
        return is_new, changed

    def apply_classification(self, ad_id: str, clf, now: float | None = None) -> None:
        """Записывает решение правил в `ads` (в `labels` попадают только ответы админа/аудита)."""
        stamp = time.time() if now is None else now
        row = self.connection.execute(
            "SELECT status, price, currency, price_kind, stats_override FROM ads WHERE ad_id = ?",
            (ad_id,),
        ).fetchone()
        eligible = (
            row is not None
            and clf.decision == "accepted"
            and clf.intent != "exchange"
            and row["status"] == "active"
            # negotiable: цена указана конкретно, «торг возможен» статистику не режет.
            # Исключаем только budget («договорная» без твёрдой цены) и прочее без цены.
            and row["price_kind"] in ("fixed", "negotiable")
            and row["currency"] == "KZT"
            and row["price"] is not None
            and row["price"] > 0
        )
        forced_in = (
            row is not None
            and row["stats_override"] == 1
            and clf.decision == "accepted"
            and clf.intent != "exchange"
            and row["status"] == "active"
            and row["price"] is not None
            and row["price"] > 0
            and row["currency"] in (None, "KZT")
        )
        in_stats_on = bool(forced_in or (eligible and row["stats_override"] != 0))
        self.connection.execute(
            """
            UPDATE ads SET
                group_key = ?, group_name = ?, intent = ?, decision = ?,
                decision_reason = ?, confidence_raw = ?, confidence_calibrated = ?,
                classifier_version = ?, rules_version = ?, threshold_version = ?,
                attributes_json = ?, classified_at = ?,
                in_stats = CASE WHEN ? THEN in_stats ELSE 0 END
            WHERE ad_id = ?
            """,
            (
                clf.group_key, clf.group_name, clf.intent, clf.decision,
                clf.reason, clf.confidence, clf.confidence,
                clf.classifier_version, clf.rules_version, clf.threshold_version,
                json.dumps(clf.attributes, ensure_ascii=False), stamp,
                1 if in_stats_on else 0,
                ad_id,
            ),
        )
        self.connection.commit()

    def update_shadow(self, ad_id: str, group: str, confidence: float, now: float | None = None) -> None:
        """Теневое предсказание модели: решение правил не меняет."""
        stamp = time.time() if now is None else now
        self.connection.execute(
            "UPDATE ads SET model_group = ?, model_confidence = ?, model_at = ? WHERE ad_id = ?",
            (group, confidence, stamp, ad_id),
        )
        self.connection.commit()

    def enqueue_review(
        self,
        ad_id: str,
        *,
        source: str,
        reason: str,
        priority: int = 0,
        is_audit: int = 0,
        now: float | None = None,
        skip_if_labeled: bool = True,
    ) -> bool:
        """Ставит объявление в очередь проверки (не более одной открытой задачи на ad_id)."""
        if skip_if_labeled:
            labeled = self.connection.execute(
                "SELECT 1 FROM labels WHERE ad_id = ? LIMIT 1", (ad_id,)
            ).fetchone()
            if labeled is not None:
                return False
        stamp = time.time() if now is None else now
        cursor = self.connection.execute(
            """
            INSERT INTO review_queue(ad_id, source, reason, priority, is_audit, status, created_at)
            VALUES(?, ?, ?, ?, ?, 'open', ?)
            ON CONFLICT(ad_id) WHERE status = 'open' DO NOTHING
            """,
            (ad_id, source, reason, priority, is_audit, stamp),
        )
        self.connection.commit()
        return cursor.rowcount > 0

    def record_views(self, ad_id: str, views: int | None, now: float | None = None) -> int | None:
        """Пишет снимок просмотров и считает прирост к предыдущему."""
        stamp = time.time() if now is None else now
        previous = self.connection.execute(
            "SELECT views FROM view_snapshots WHERE ad_id = ? ORDER BY ts DESC LIMIT 1",
            (ad_id,),
        ).fetchone()
        delta = None
        if previous is not None and previous["views"] is not None and views is not None:
            delta = views - previous["views"]
        self.connection.execute(
            "INSERT INTO view_snapshots(ad_id, ts, views, views_delta) VALUES(?, ?, ?, ?)",
            (ad_id, stamp, views, delta),
        )
        self.connection.commit()
        return delta

    def active_ad_ids(self, limit: int) -> list[str]:
        rows = self.connection.execute(
            """
            SELECT ads.ad_id
            FROM ads
            LEFT JOIN (
                SELECT ad_id, MAX(ts) AS last_view FROM view_snapshots GROUP BY ad_id
            ) views ON views.ad_id = ads.ad_id
            WHERE ads.status = 'active'
            ORDER BY COALESCE(views.last_view, 0) ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [row["ad_id"] for row in rows]

    def refresh_ad_ids(self, limit: int) -> list[str]:
        """Активные объявления, детали которых давно не обновлялись."""
        if limit <= 0:
            return []
        rows = self.connection.execute(
            """
            SELECT ad_id
            FROM ads
            WHERE status = 'active'
            ORDER BY COALESCE(last_detail_at, first_seen, 0) ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [row["ad_id"] for row in rows]

    def counts(self) -> dict[str, int]:
        return {
            "ads": self.connection.execute("SELECT COUNT(*) FROM ads").fetchone()[0],
            "snapshots": self.connection.execute("SELECT COUNT(*) FROM ad_snapshots").fetchone()[0],
            "views": self.connection.execute("SELECT COUNT(*) FROM view_snapshots").fetchone()[0],
            "queue_open": self.connection.execute(
                "SELECT COUNT(*) FROM review_queue WHERE status = 'open'"
            ).fetchone()[0],
            "labels": self.connection.execute("SELECT COUNT(*) FROM labels").fetchone()[0],
            "archived": self.connection.execute(
                "SELECT COUNT(*) FROM archived_ids"
            ).fetchone()[0],
        }


def connect(path: str | Path) -> sqlite3.Connection:
    db.init(path)
    return db.connect(path)
