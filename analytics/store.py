"""Запись карточек, цены и просмотров в аналитическую SQLite.

Слой намеренно тонкий: разбирает ответ `/api/v1/offers/{id}/`, кладёт
сырой JSON и вычисляет производные поля. Никакой классификации здесь нет —
она появится отдельным этапом и сможет переиграть уже собранные данные.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from . import db


def price_fields(ad: dict) -> tuple[int | None, str | None, str]:
    """Возвращает (цена, валюта, тип цены).

    В API цена лежит не в верхнем уровне, а в params[key=price].value.
    `arranged`/`budget` — «договорная» и рассрочка; такие цены не идут в
    медианы, но объявление остаётся в базе.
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
    # «Торг возможен» — это всё ещё конкретная цена, она годится для медиан.
    # «Договорная» (budget) — нет: там числа нет вовсе.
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
        rows = self.connection.execute("SELECT ad_id FROM ads").fetchall()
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
                valid_to, status, first_seen, last_seen, raw_json
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                raw_json = excluded.raw_json
            """,
            (
                ad_id, ad.get("url"), ad.get("title"), ad.get("description"),
                subcategory(ad), category.get("id") if isinstance(category, dict) else None,
                price, currency, kind, _location(ad, "region"), _location(ad, "city"),
                _location(ad, "district"), seller_id, seller_name, business,
                ad.get("created_time"), ad.get("last_refresh_time"), ad.get("valid_to_time"),
                ad.get("status"), stamp, stamp, json.dumps(ad, ensure_ascii=False),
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

    def counts(self) -> dict[str, int]:
        return {
            "ads": self.connection.execute("SELECT COUNT(*) FROM ads").fetchone()[0],
            "snapshots": self.connection.execute("SELECT COUNT(*) FROM ad_snapshots").fetchone()[0],
            "views": self.connection.execute("SELECT COUNT(*) FROM view_snapshots").fetchone()[0],
        }


def connect(path: str | Path) -> sqlite3.Connection:
    db.init(path)
    return db.connect(path)
