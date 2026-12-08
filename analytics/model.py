"""Теневая модель второго мнения: TF-IDF-подобный Naive Bayes по меткам админа.

Модель обучается на `labels` (текст объявления → категория/отказ) и только
записывает своё предсказание в служебные колонки `model_*`. Решение правил
она не меняет до отдельного включения после проверки в теневом режиме.

Запуск:
    .venv/bin/python -m analytics.model --train
    .venv/bin/python -m analytics.model --predict "Видеокарта RTX 3060"
"""
from __future__ import annotations

import argparse
import json
import math
import time
from collections import Counter, defaultdict
from pathlib import Path

from . import config
from .classify import normalize
from .store import Store

MODEL_PATH = Path(__file__).resolve().parent.parent / "data" / "analytics_model.json"
MIN_PER_CLASS = 3
MIN_TOTAL = 30


def _tokens(text: str) -> list[str]:
    return normalize(text).split()


def training_rows(store: Store) -> list[tuple[list[str], str]]:
    rows = store.connection.execute(
        """
        SELECT l.decision, l.group_key, a.title, a.description
        FROM labels l JOIN ads a ON a.ad_id = l.ad_id
        ORDER BY l.created_at ASC
        """
    ).fetchall()
    out = []
    for row in rows:
        text = f"{row['title'] or ''} {row['description'] or ''}"
        tokens = _tokens(text)
        if not tokens:
            continue
        if row["decision"] == "rejected" or not row["group_key"]:
            label = "reject"
        else:
            label = row["group_key"].split("/", 1)[0]
            if label in ("ssd", "hdd"):
                label = "storage"
        out.append((tokens, label))
    return out


def train(rows: list[tuple[list[str], str]], *, alpha: float = 1.0) -> dict | None:
    """Обучает мультиномиальный Naive Bayes; None при недостатке данных."""
    by_class: dict[str, Counter] = defaultdict(Counter)
    totals: Counter = Counter()
    vocab: set[str] = set()
    for tokens, label in rows:
        by_class[label].update(tokens)
        totals[label] += len(tokens)
        vocab.update(tokens)
    usable = {c: counts for c, counts in by_class.items()
              if sum(1 for _t, lab in rows if lab == c) >= MIN_PER_CLASS}
    total_rows = sum(1 for _t, lab in rows if lab in usable)
    if not usable or total_rows < MIN_TOTAL:
        return None
    return {
        "version": "nb-v1",
        "alpha": alpha,
        "vocab_size": len(vocab),
        "trained_at": time.time(),
        "train_rows": total_rows,
        "classes": {
            label: {
                "prior": sum(1 for _t, lab in rows if lab == label) / total_rows,
                "total_tokens": totals[label],
                "counts": dict(counts),
            }
            for label, counts in usable.items()
        },
    }


def predict(artifact: dict, text: str) -> tuple[str, float] | None:
    """Возвращает (класс, уверенность) или None при пустом тексте."""
    tokens = _tokens(text)
    if not tokens or not artifact.get("classes"):
        return None
    alpha = float(artifact.get("alpha", 1.0))
    vocab = max(int(artifact.get("vocab_size", 1)), 1)
    scores: dict[str, float] = {}
    for label, info in artifact["classes"].items():
        counts = info["counts"]
        denom = info["total_tokens"] + alpha * vocab
        score = math.log(max(info["prior"], 1e-12))
        for token in tokens:
            score += math.log((counts.get(token, 0) + alpha) / denom)
        scores[label] = score
    best = max(scores, key=scores.get)
    top = scores[best]
    total = sum(math.exp(s - top) for s in scores.values())
    confidence = 1.0 / total if total else 0.0
    return best, round(confidence, 4)


def save(artifact: dict, path: Path | None = None) -> Path:
    target = Path(path) if path is not None else MODEL_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(artifact, ensure_ascii=False), encoding="utf-8")
    return target


def load(path: Path | None = None) -> dict | None:
    target = Path(path) if path is not None else MODEL_PATH
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def train_and_save(store: Store, path: Path | None = None) -> dict | None:
    artifact = train(training_rows(store))
    if artifact is None:
        return None
    save(artifact, path)
    return artifact


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Теневая модель аналитики")
    parser.add_argument("--train", action="store_true", help="обучить на метках и сохранить артефакт")
    parser.add_argument("--predict", help="предсказать класс для текста")
    parser.add_argument("--path", default=str(MODEL_PATH))
    args = parser.parse_args(argv)

    path = Path(args.path)
    if args.predict:
        artifact = load(path)
        if artifact is None:
            print("Модель не обучена: выполните --train после набора меток.")
            return 2
        print(predict(artifact, args.predict))
        return 0

    cfg = config.load()
    with Store(cfg.db_path) as store:
        artifact = train_and_save(store, path)
    if artifact is None:
        print(f"Недостаточно меток: нужно >= {MIN_TOTAL} размеченных объявлений "
              f"и >= {MIN_PER_CLASS} на класс.")
        return 2
    print(f"Модель обучена на {artifact['train_rows']} строках, классы: "
          f"{', '.join(sorted(artifact['classes']))} → {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
