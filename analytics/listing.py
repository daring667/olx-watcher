"""Разбор страницы выдачи: числовой ID и ссылка объявления.

Карточка OLX содержит `id="403753833"` — это тот же ID, который принимают
`/api/v1/offers/{id}/` и GraphQL просмотров. В ссылке лежит только короткий
токен (`IDrk6OB`), поэтому брать ad_id из URL нельзя: API по нему отдаёт 404.
"""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urljoin

from bs4 import BeautifulSoup


@dataclass(frozen=True)
class ListingRef:
    ad_id: str
    url: str


def extract_refs(html: str, base_url: str) -> list[ListingRef]:
    soup = BeautifulSoup(html, "html.parser")
    grids = soup.select('[data-testid="listing-grid"]')
    # Первый блок — результаты поиска, второй — рекомендации OLX со всего сайта.
    scope = grids[0] if grids else soup

    found: dict[str, ListingRef] = {}
    for card in scope.select('[data-cy="l-card"], [data-testid="l-card"]'):
        ad_id = str(card.get("id") or "").strip()
        if not ad_id.isdigit():
            continue
        link = card.select_one('a[href*="/obyavlenie/"]')
        if not link:
            continue
        url = urljoin(base_url, link["href"]).split("?")[0]
        found.setdefault(ad_id, ListingRef(ad_id=ad_id, url=url))
    return list(found.values())
