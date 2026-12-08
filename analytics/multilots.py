"""Разбор лот-объявлений с прайсом в описании.

Продавец одним объявлением продаёт десятки позиций строками вида
«Процессор i5 3470 … за 12000», «Монитор на 19 за 10000». Целиком такая
карточка в аналитику не годится (нет одной цены и одного товара), но каждая
строка — полноценная позиция. Мы создаём дочерние карточки
(`{parent_id}#{n}`) с ценой из строки, а родитель помечаем как лот.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .classify import Classification, classify

_PRICE = re.compile(
    r"(?:цена|стоимость|стоит|за)\s*[:=]?\s*(\d{1,3}(?:[\s\u00a0]\d{3})+|\d{3,9})\s*(?:тг|тенге|₸|kzt)?",
    re.IGNORECASE,
)
_PRODUCT_NOUN = re.compile(
    r"\b(видеокарт\w*|процессор\w*|материнск\w*|озу|оперативн|ssd|hdd|nvme|"
    r"накопител\w*|жестк\w*|блок\w* питани\w*|корпус\w*|кулер\w*|монитор\w*)\b",
    re.IGNORECASE,
)
_MIN_PRICE = 500


@dataclass
class LineItem:
    title: str
    price: int
    classification: Classification


def _split_lines(description: str | None) -> list[str]:
    parts = re.split(r"<br\s*/?>|\n", description or "")
    return [re.sub(r"\s+", " ", part).strip(" •-–—") for part in parts if part.strip()]


def _classify_line(line: str) -> Classification:
    # «Монитор на 19» — OLX-стиль без слова inch/дюйм: подсказываем классификатору.
    if "монитор" in line.lower():
        line = re.sub(r"\bна\s+(\d{2}(?:[.,]\d)?)\b", r"\1 inch", line, count=1)
    return classify(line, None, None)


def parse_items(description: str | None) -> tuple[list[LineItem], int]:
    """Возвращает (принятые позиции, число пропущенных товарных строк с ценой)."""
    items: list[LineItem] = []
    seen: set[tuple[str, int]] = set()
    skipped = 0
    for line in _split_lines(description):
        match = _PRICE.search(line)
        if not match:
            continue
        amount = int(re.sub(r"\D", "", match.group(1)) or 0)
        if amount < _MIN_PRICE:
            if _PRODUCT_NOUN.search(line):
                skipped += 1
            continue
        clf = _classify_line(line)
        if clf.decision != "accepted" or not clf.group_key:
            # Строки вида «i3 12100F цена 45 000» без слова «процессор» проходят
            # по принятой классификации выше; здесь считаем только товарные строки.
            if _PRODUCT_NOUN.search(line):
                skipped += 1
            continue
        key = (clf.group_key, amount)
        if key in seen:
            continue
        seen.add(key)
        items.append(LineItem(title=line[:200], price=amount, classification=clf))
    return items, skipped


def is_multi(items: list[LineItem]) -> bool:
    """Лот, если позиций ≥2 и они не об одном и том же товаре."""
    if len(items) < 2:
        return False
    distinct = {item.classification.group_key for item in items}
    return len(distinct) >= 2 or len(items) >= 3
