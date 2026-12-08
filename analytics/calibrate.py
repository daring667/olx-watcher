"""Калибровка порогов классификатора по меткам админа и аудита.

Запуск:
    .venv/bin/python -m analytics.calibrate            # отчёт без применения
    .venv/bin/python -m analytics.calibrate --apply    # сохранить пороги в meta

Считает по меткам, где в `features_json` сохранено решение классификатора
на момент проверки: точность accepted при разных порогах и долю ложных
rejected. Выборка очереди смещена (disputed + аудит), поэтому порог
автоматически применяется только при достаточном объёме данных.
"""
from __future__ import annotations

import argparse
import json
import time

from . import config
from .db import get_meta, set_meta
from .store import Store


def labeled_rows(store: Store) -> list[dict]:
    rows = store.connection.execute(
        """
        SELECT l.ad_id, l.decision, l.group_key, l.source, l.features_json,
               a.confidence_raw AS current_confidence
        FROM labels l JOIN ads a ON a.ad_id = l.ad_id
        ORDER BY l.created_at ASC
        """
    ).fetchall()
    out = []
    for row in rows:
        try:
            features = json.loads(row["features_json"] or "{}")
        except ValueError:
            continue
        classifier_decision = features.get("classifier_decision")
        score = features.get("confidence_raw", row["current_confidence"])
        if classifier_decision is None or score is None:
            continue
        out.append({
            "ad_id": row["ad_id"],
            "human_decision": row["decision"],
            "human_group": row["group_key"],
            "source": row["source"],
            "classifier_decision": classifier_decision,
            "score": float(score),
        })
    return out


def sweep(rows: list[dict], thresholds: list[float] | None = None) -> list[dict]:
    thresholds = thresholds or [round(0.50 + 0.05 * i, 2) for i in range(10)]
    result = []
    human_accepted = [r for r in rows if r["human_decision"] == "accepted"]
    for t in thresholds:
        pred_accept = [r for r in rows if r["classifier_decision"] == "accepted" and r["score"] >= t]
        tp = sum(1 for r in pred_accept if r["human_decision"] == "accepted")
        precision = tp / len(pred_accept) if pred_accept else None
        false_rejects = sum(
            1 for r in human_accepted if r["classifier_decision"] == "rejected"
        )
        result.append({
            "threshold": t,
            "predicted_accepted": len(pred_accept),
            "precision_accepted": round(precision, 4) if precision is not None else None,
            "false_rejected_rate": round(false_rejects / len(human_accepted), 4) if human_accepted else None,
        })
    return result


def recommend(rows: list[dict], *, target_precision: float = 0.95, min_predicted: int = 10) -> float | None:
    """Наименьший порог с точностью accepted не ниже целевой."""
    for row in sweep(rows):
        if (row["precision_accepted"] is not None
                and row["precision_accepted"] >= target_precision
                and row["predicted_accepted"] >= min_predicted):
            return row["threshold"]
    return None


def build_report(store: Store, cfg: config.AnalyticsConfig) -> dict:
    rows = labeled_rows(store)
    suggested = recommend(rows)
    total_human_accepted = sum(1 for r in rows if r["human_decision"] == "accepted")
    return {
        "labels_with_classifier": len(rows),
        "human_accepted": total_human_accepted,
        "current": {
            "accept": cfg.classifier.accept,
            "reject": cfg.classifier.reject,
            "threshold_version": get_meta(store.connection, "threshold_version", cfg.classifier.threshold_version),
        },
        "suggested_accept": suggested,
        "sufficient_data": len(rows) >= 30 and suggested is not None,
        "sweep": sweep(rows),
        "note": "Выборка очереди смещена (disputed + аудит): порог применяется только при достаточном объёме меток.",
    }


def apply_thresholds(store: Store, accept: float, reject: float | None = None, *, now: float | None = None) -> str:
    stamp = time.time() if now is None else now
    version = f"cal-{int(stamp)}"
    set_meta(store.connection, "threshold_accept", str(accept))
    if reject is not None:
        set_meta(store.connection, "threshold_reject", str(reject))
    set_meta(store.connection, "threshold_version", version)
    store.connection.commit()
    return version


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Калибровка порогов классификатора")
    parser.add_argument("--apply", action="store_true", help="сохранить предложенный порог в meta")
    parser.add_argument("--reject", type=float, help="порог rejected при применении (по умолчанию — текущий)")
    args = parser.parse_args(argv)

    cfg = config.load()
    with Store(cfg.db_path) as store:
        report = build_report(store, cfg)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        if args.apply:
            if not report["sufficient_data"]:
                print("Недостаточно меток для автоматического применения порога.")
                return 2
            version = apply_thresholds(
                store, float(report["suggested_accept"]),
                reject=args.reject,
            )
            print(f"Применён порог accept={report['suggested_accept']} (версия {version})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
