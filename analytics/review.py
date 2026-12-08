"""Очередь проверки админа и запись меток в `labels`.

CLI:
    .venv/bin/python -m analytics.review list
    .venv/bin/python -m analytics.review show <ad_id>
    .venv/bin/python -m analytics.review accept <ad_id> [--group gpu/rtx3060/12gb] [--tag ...] [--comment ...]
    .venv/bin/python -m analytics.review reject <ad_id> [--tag ...] [--comment ...]
    .venv/bin/python -m analytics.review skip <ad_id>
    .venv/bin/python -m analytics.review stats
"""
from __future__ import annotations

import argparse
import json
import sys
import time

from . import aggregate, config
from .classify import GROUP_NAMES
from .store import Store

VALID_TAGS = ("не тот товар", "комплект", "запчасти", "цена-приманка", "дубль", "другое")


def list_queue(
    store: Store,
    *,
    limit: int = 20,
    source: str | None = None,
) -> list[dict]:
    sql = """
        SELECT q.id, q.ad_id, q.source, q.reason, q.priority, q.is_audit, q.created_at,
               a.title, a.price, a.currency, a.price_kind, a.city,
               a.group_key, a.decision, a.confidence_raw, a.url
        FROM review_queue q
        JOIN ads a ON a.ad_id = q.ad_id
        WHERE q.status = 'open'
    """
    params: list = []
    if source:
        sql += " AND q.source = ?"
        params.append(source)
    sql += " ORDER BY q.priority ASC, q.created_at ASC LIMIT ?"
    params.append(max(1, int(limit)))
    return [dict(row) for row in store.connection.execute(sql, params).fetchall()]


def show_item(store: Store, ad_id: str) -> dict | None:
    ad = store.connection.execute("SELECT * FROM ads WHERE ad_id = ?", (ad_id,)).fetchone()
    if ad is None:
        return None
    queue = store.connection.execute(
        "SELECT * FROM review_queue WHERE ad_id = ? ORDER BY created_at DESC LIMIT 1",
        (ad_id,),
    ).fetchone()
    labels = store.connection.execute(
        "SELECT * FROM labels WHERE ad_id = ? ORDER BY created_at DESC",
        (ad_id,),
    ).fetchall()
    result = dict(ad)
    result.pop("raw_json", None)
    result["queue"] = dict(queue) if queue else None
    result["labels"] = [dict(row) for row in labels]
    return result


def resolve(
    store: Store,
    ad_id: str,
    decision: str,
    *,
    group_key: str | None = None,
    tags: list[str] | tuple[str, ...] = (),
    comment: str | None = None,
    by: str = "admin",
    now: float | None = None,
) -> dict:
    """Фиксирует решение админа в `labels`, обновляет `ads` и закрывает очередь."""
    if decision not in ("accepted", "rejected"):
        raise ValueError(f"недопустимое решение: {decision!r}")
    stamp = time.time() if now is None else now

    ad = store.connection.execute("SELECT * FROM ads WHERE ad_id = ?", (ad_id,)).fetchone()
    if ad is None:
        raise KeyError(f"объявление не найдено: {ad_id}")

    open_item = store.connection.execute(
        "SELECT id, source FROM review_queue WHERE ad_id = ? AND status = 'open'",
        (ad_id,),
    ).fetchone()
    source = open_item["source"] if open_item is not None else "manual"

    final_group = group_key if group_key is not None else ad["group_key"]
    prefix = final_group.split("/", 1)[0] if final_group else None
    final_group_name = GROUP_NAMES.get(prefix, ad["group_name"]) if prefix else ad["group_name"]

    try:
        attrs = json.loads(ad["attributes_json"] or "{}")
    except ValueError:
        attrs = {}

    features = {
        "title": ad["title"],
        "description": (ad["description"] or "")[:300],
        "price": ad["price"],
        "price_kind": ad["price_kind"],
        "currency": ad["currency"],
        "subcategory": ad["subcategory"],
        "city": ad["city"],
        "attributes": attrs,
        "classifier_decision": ad["decision"],
        "classifier_group": ad["group_key"],
        "confidence_raw": ad["confidence_raw"],
    }

    clean_tags = [str(tag).strip() for tag in tags if str(tag).strip()]
    store.connection.execute(
        """
        INSERT INTO labels(
            ad_id, decision, group_key, tags, comment, features_json, source,
            classifier_version, rules_version, threshold_version, created_at, created_by
        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            ad_id,
            decision,
            final_group,
            json.dumps(clean_tags, ensure_ascii=False),
            comment,
            json.dumps(features, ensure_ascii=False),
            source,
            ad["classifier_version"],
            ad["rules_version"],
            ad["threshold_version"],
            stamp,
            by,
        ),
    )

    eligible = (
        decision == "accepted"
        and (ad["intent"] or "sell") != "exchange"
        and ad["status"] == "active"
        and ad["price_kind"] == "fixed"
        and ad["currency"] == "KZT"
        and (ad["price"] or 0) > 0
    )
    store.connection.execute(
        """
        UPDATE ads SET
            decision = ?, group_key = ?, group_name = ?,
            decision_reason = 'manual_review',
            in_stats = CASE WHEN ? THEN in_stats ELSE 0 END
        WHERE ad_id = ?
        """,
        (decision, final_group, final_group_name, 1 if eligible else 0, ad_id),
    )

    if open_item is not None:
        store.connection.execute(
            "UPDATE review_queue SET status = 'done', resolved_at = ? WHERE id = ?",
            (stamp, open_item["id"]),
        )

    store.connection.commit()
    return {
        "ad_id": ad_id,
        "decision": decision,
        "group_key": final_group,
        "source": source,
    }


def skip(store: Store, ad_id: str, *, now: float | None = None) -> bool:
    stamp = time.time() if now is None else now
    cursor = store.connection.execute(
        "UPDATE review_queue SET status = 'skipped', resolved_at = ? "
        "WHERE ad_id = ? AND status = 'open'",
        (stamp, ad_id),
    )
    store.connection.commit()
    return cursor.rowcount > 0


def quality_report(store: Store) -> dict[str, object]:
    metrics = aggregate.audit_metrics(store.connection)
    by_decision = {
        row["decision"] or "unclassified": row["c"]
        for row in store.connection.execute(
            "SELECT decision, COUNT(*) c FROM ads GROUP BY decision"
        ).fetchall()
    }
    metrics["ads_by_decision"] = by_decision
    return metrics


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Очередь проверки аналитики OLX")
    parser.add_argument("--db", help="Путь к analytics.sqlite3")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="Список открытых задач")
    p_list.add_argument("--limit", type=int, default=20)
    p_list.add_argument("--source", choices=("disputed", "audit"))

    p_show = sub.add_parser("show", help="Карточка объявления")
    p_show.add_argument("ad_id")

    p_accept = sub.add_parser("accept", help="Отправить в аналитику")
    p_accept.add_argument("ad_id")
    p_accept.add_argument("--group")
    p_accept.add_argument("--tag", action="append", default=[])
    p_accept.add_argument("--comment")

    p_reject = sub.add_parser("reject", help="Отклонить из аналитики")
    p_reject.add_argument("ad_id")
    p_reject.add_argument("--tag", action="append", default=[])
    p_reject.add_argument("--comment")

    p_skip = sub.add_parser("skip", help="Пропустить задачу")
    p_skip.add_argument("ad_id")

    sub.add_parser("stats", help="Качество данных и аудит")

    args = parser.parse_args(argv)
    db_path = args.db or config.load().db_path

    with Store(db_path) as store:
        if args.cmd == "list":
            items = list_queue(store, limit=args.limit, source=args.source)
            if not items:
                print("Очередь пуста.")
                return 0
            for item in items:
                price = f"{item['price']} {item['currency'] or ''}".strip() if item["price"] is not None else "—"
                print(
                    f"[{item['source']:8s}] {item['ad_id']} | {item['reason']:16s} | "
                    f"{str(item['group_key']):20s} | {price:12s} | {(item['title'] or '')[:55]}"
                )
            return 0

        if args.cmd == "show":
            item = show_item(store, args.ad_id)
            if item is None:
                print(f"Не найдено: {args.ad_id}", file=sys.stderr)
                return 1
            print(json.dumps(item, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "accept":
            res = resolve(
                store, args.ad_id, "accepted",
                group_key=args.group, tags=args.tag, comment=args.comment,
            )
            print(json.dumps(res, ensure_ascii=False))
            return 0

        if args.cmd == "reject":
            res = resolve(
                store, args.ad_id, "rejected",
                tags=args.tag, comment=args.comment,
            )
            print(json.dumps(res, ensure_ascii=False))
            return 0

        if args.cmd == "skip":
            ok = skip(store, args.ad_id)
            print("skipped" if ok else "not_open")
            return 0 if ok else 1

        if args.cmd == "stats":
            print(json.dumps(quality_report(store), ensure_ascii=False, indent=2))
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
