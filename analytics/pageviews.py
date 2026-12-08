"""Просмотры объявлений через публичный GraphQL OLX.

Проверено вручную: эндпоинт отвечает анонимно и принимает несколько
объявлений в одном запросе через GraphQL-алиасы. Счётчик кумулятивный,
поэтому прирост считаем как разницу соседних снимков.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from curl_cffi import requests as impersonated

from . import budget

GRAPHQL_URL = "https://production-graphql.eu-sharedservices.olxcdn.com/graphql"
HEADERS = {
    "Authorization": "ANONYMOUS",
    "site": "olxkz",
    "x-client": "DESKTOP",
    "Accept": "*/*",
    "Accept-Language": "ru",
    "Content-Type": "application/json",
    "Origin": "https://www.olx.kz",
    "Referer": "https://www.olx.kz/",
}
AD_ID = re.compile(r"^\d{1,20}$")


@dataclass
class PageViewsResult:
    views: dict[str, int | None] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def _query(ids: list[str]) -> str:
    parts = [
        f'a{index}: myAds {{ pageViews(adId: "{ad_id}") {{ pageViews }} }}'
        for index, ad_id in enumerate(ids)
    ]
    return "query PageViewsBatch { " + " ".join(parts) + " }"


def _session() -> impersonated.Session:
    session = impersonated.Session(impersonate="chrome")
    session.headers.update(HEADERS)
    return session


def _record(*args, **kwargs) -> None:
    """Метрика не должна ронять сбор, если база временно занята."""
    try:
        budget.record_request(*args, **kwargs)
    except Exception:
        pass


def fetch(
    ad_ids: list[str | int],
    *,
    session: impersonated.Session | None = None,
    db_path=None,
    batch_size: int = 50,
    timeout: int = 25,
    service: str = "analytics",
    rate_per_min: float | None = None,
    burst: float | None = None,
) -> PageViewsResult:
    """Снимает просмотры пачками. Ошибки не прерывают остальные пачки.

    Пачка из 100 объявлений упирается во внутренний таймаут статистики OLX
    («Operation timed out after 100ms»), поэтому по умолчанию 50. Если пачка
    всё же вернула ошибки, она автоматически делится пополам и повторяется:
    потерять одно объявление дешевле, чем весь снимок просмотров.
    """
    result = PageViewsResult()
    clean: list[str] = []
    for raw in ad_ids:
        ad_id = str(raw).strip()
        if AD_ID.match(ad_id):
            clean.append(ad_id)
        else:
            result.errors.append(f"некорректный ad_id: {raw!r}")

    # Убираем дубли, сохраняя порядок.
    clean = list(dict.fromkeys(clean))
    if not clean:
        return result

    client = session or _session()
    size = max(1, int(batch_size))

    def process(chunk: list[str]) -> None:
        try:
            budget.acquire(
                service, "pageviews", cost=1, db_path=db_path,
                rate_per_min=rate_per_min, burst=burst, max_wait=180,
            )
            started = time.monotonic()
            response = client.post(
                GRAPHQL_URL, headers=HEADERS,
                json={"operationName": "PageViewsBatch", "query": _query(chunk), "variables": {}},
                timeout=timeout,
            )
            latency_ms = int((time.monotonic() - started) * 1000)
            status = response.status_code
            if status >= 400:
                _record(
                    service, "pageviews", status=status, latency_ms=latency_ms,
                    ok=False, note=f"HTTP {status}", db_path=db_path,
                )
                if status in (403, 429):
                    budget.penalize(service, "pageviews", status=status, db_path=db_path)
                result.errors.append(f"HTTP {status}")
                return

            payload = response.json()
            if not isinstance(payload, dict):
                result.errors.append("неожиданный ответ GraphQL")
                _record(service, "pageviews", status=status, latency_ms=latency_ms,
                        ok=False, note="non-dict payload", db_path=db_path)
                return

            data = payload.get("data") or {}
            values: dict[str, int | None] = {}
            for index, ad_id in enumerate(chunk):
                node = data.get(f"a{index}") or {}
                page_views = node.get("pageViews")
                values[ad_id] = None if page_views is None else page_views.get("pageViews")

            graph_errors = payload.get("errors") or []
            messages = [str(item.get("message", item)) for item in graph_errors]
            _record(
                service, "pageviews", status=status, latency_ms=latency_ms,
                ok=not messages, note="; ".join(messages)[:300] or None, db_path=db_path,
            )

            if messages and len(chunk) > 1:
                # Таймаут статистики OLX лечится размером пачки: делим и повторяем.
                result.errors.extend(messages)
                middle = len(chunk) // 2
                process(chunk[:middle])
                process(chunk[middle:])
                return

            result.errors.extend(messages)
            for ad_id, views in values.items():
                # Пустое значение при ошибке — не «ноль просмотров», а
                # недоступные данные: такой снимок в базу не пишем.
                if views is not None or not messages:
                    result.views[ad_id] = views
        except Exception as error:  # сеть, JSON, блокировка базы — пачка не роняет цикл
            _record(
                service, "pageviews", ok=False,
                note=f"{type(error).__name__}: {error}"[:300], db_path=db_path,
            )
            result.errors.append(f"{type(error).__name__}: {error}")

    for start in range(0, len(clean), size):
        process(clean[start:start + size])

    result.errors = list(dict.fromkeys(result.errors))
    return result
