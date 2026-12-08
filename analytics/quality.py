"""Патруль качества аналитики: поиск подозрительных классификаций в базе.

Сканирует уже собранные объявления по эвристикам, которые ловят классы
ошибок регулярок (пример: старая «GeForce 7600 GT», попавшая в `rx7600`):

- `brand_mismatch` — заголовок называет вендора другой платформы;
- `implicit_gpu` — группа GPU выведена из голого числа без явной модели;
- `lot_unparsed` — лот с прайсом в описании, но без дочерних карточек;
- `other_in_stats` — принято в статистику с группой `*/other`;
- `exchange_in_stats` — «обмен» с флагом статистики.

Запуск:
    .venv/bin/python -m analytics.quality            # отчёт
    .venv/bin/python -m analytics.quality --apply-fix  # переразметка по текущим правилам + повторный скан
"""
from __future__ import annotations

import argparse
import json
import re

from . import config, multilots
from .classify import normalize
from .store import Store

NVIDIA_TITLE = re.compile(r"\b(geforce|gtx|gt|nvidia)\b")
AMD_TITLE = re.compile(r"\b(radeon|rx|r9|r7)\b")
BRAND_PREFIX = re.compile(r"^(arc-[ab]|rx|rtx|gtx|gt|r[579]-?)(.*)$")


def _explicit_model_present(group_key: str, text: str) -> bool:
    """Явно ли в тексте названа модель группы (а не выведена из голого числа)."""
    base = group_key.split("/", 1)[1] if "/" in group_key else group_key
    base = base.split("/")[0]
    match = BRAND_PREFIX.match(base)
    if not match:
        return True  # прочие группы не проверяем этим паттерном
    brand, rest = match.group(1).rstrip("-"), match.group(2)
    digits = re.match(r"\d+", rest)
    if not digits:
        return brand in text
    number = digits.group(0)
    suffix = rest[len(number):].lstrip("-")
    candidates = {number}
    if suffix:
        candidates.update({f"{number}{suffix}", f"{number} {suffix}", f"{number}-{suffix}"})
    for candidate in candidates:
        for brand_variant in {brand, brand.replace("-", " ")}:
            if re.search(rf"\b{re.escape(brand_variant)}\s?{re.escape(candidate)}\b", text):
                return True
        if brand in ("gt", "gtx") and re.search(rf"\b{re.escape(candidate)}\s?{re.escape(brand)}\b", text):
            return True  # обратный порядок «7600 GT»
    # «Radeon 5700XT» / «GeForce 7600»: вендор словом, модель числом с суффиксом
    vendor_word = "radeon" if brand in ("rx", "r9", "r7") else "geforce"
    if vendor_word in text:
        for candidate in candidates:
            if re.search(rf"\b{re.escape(candidate)}\b", text):
                return True
    return False


def scan(store: Store) -> dict[str, dict]:
    rows = store.connection.execute(
        """
        SELECT ad_id, title, description, group_key, decision, decision_reason,
               intent, in_stats, price_kind
        FROM ads
        """
    ).fetchall()
    children_parents = {
        r[0].split("#", 1)[0]
        for r in store.connection.execute(
            "SELECT ad_id FROM ads WHERE ad_id LIKE '%#%'"
        ).fetchall()
    }

    found: dict[str, list[str]] = {
        "brand_mismatch": [], "implicit_gpu": [], "lot_unparsed": [],
        "other_in_stats": [], "exchange_in_stats": [],
    }

    for row in rows:
        ad_id = row["ad_id"]
        if "#" in ad_id:
            continue  # дочерние позиции лотов проверяются как обычные строки прайса
        group_key = row["group_key"] or ""
        prefix = group_key.split("/", 1)[0]
        title_norm = normalize(row["title"])

        # 1) Бренд заголовка против группы (для GPU бренд — начало модели, не префикс gpu/)
        model_brand = ""
        if prefix == "gpu" and "/" in group_key:
            model_brand = re.match(r"^(rx|rtx|gtx|gt|arc|r[579])", group_key.split("/", 1)[1]).group(1) \
                if re.match(r"^(rx|rtx|gtx|gt|arc|r[579])", group_key.split("/", 1)[1]) else ""
        if model_brand in ("rx", "r9", "r7") and NVIDIA_TITLE.search(title_norm) and not AMD_TITLE.search(title_norm):
            found["brand_mismatch"].append(ad_id)
        elif model_brand in ("rtx", "gtx", "gt") and AMD_TITLE.search(title_norm) and not NVIDIA_TITLE.search(title_norm):
            found["brand_mismatch"].append(ad_id)

        # 2) GPU без явной модели
        if prefix == "gpu" and group_key.startswith("gpu/") and not group_key.endswith(("/other", "/multiple", "/laptop", "/accessory")):
            text = normalize(f"{row['title'] or ''} {row['description'] or ''}")
            base = group_key.split("/", 1)[1].split("/")[0]
            if not _explicit_model_present(f"gpu/{base}", text):
                found["implicit_gpu"].append(ad_id)

        # 3) Лот с прайсом, но без детей
        if (row["decision"] == "disputed" and row["decision_reason"] in ("lot", "multiple_items")
                and ad_id not in children_parents):
            items, _skipped = multilots.parse_items(row["description"])
            if items:
                found["lot_unparsed"].append(ad_id)

        # 4) /other в статистике
        if row["in_stats"] and group_key.endswith("/other"):
            found["other_in_stats"].append(ad_id)

        # 5) Обмен в статистике
        if row["in_stats"] and row["intent"] == "exchange":
            found["exchange_in_stats"].append(ad_id)

    return {
        name: {"count": len(ids), "examples": ids[:5], "ids": ids}
        for name, ids in found.items()
    }


def scan_summary(store_or_conn) -> dict:
    """Сводка для панели/healthcheck: работает и со Store, и с соединением."""
    connection = getattr(store_or_conn, "connection", store_or_conn)
    class _Shim:
        pass
    shim = _Shim()
    shim.connection = connection
    result = scan(shim)  # type: ignore[arg-type]
    counts = {name: data["count"] for name, data in result.items()}
    counts["suspicious_total"] = sum(counts.values())
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Патруль качества классификаций")
    parser.add_argument("--apply-fix", action="store_true",
                        help="переразметить базу текущими правилами и просканировать снова")
    args = parser.parse_args(argv)

    cfg = config.load()
    with Store(cfg.db_path) as store:
        before = scan(store)
        print("== до ==")
        print(json.dumps(before, ensure_ascii=False, indent=2))
        if args.apply_fix:
            from .collector import reclassify_all
            print("переразметка:", reclassify_all(store, cfg))
            after = scan(store)
            print("== после ==")
            print(json.dumps(after, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
