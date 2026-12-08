"""OLX-помощник: полный обход выдачи, Telegram-кнопки и база избранного."""
from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
from datetime import datetime
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import requests
import yaml
from bs4 import BeautifulSoup
from curl_cffi import requests as impersonated

ROOT = Path(__file__).parent
STATE_PATH = ROOT / "data" / "watcher.sqlite3"

# OLX стоит за CloudFront, который режет запросы по TLS-отпечатку клиента,
# а не по заголовкам: с сервера обычный requests получает 403 при любом наборе
# User-Agent и Sec-Fetch-*, тогда как curl проходит. curl_cffi имитирует
# отпечаток Chrome, поэтому выдача открывается и с Linux-машины.
IMPERSONATE = "chrome"
HEADERS = {"Accept-Language": "ru-RU,ru;q=0.9,en;q=0.7"}

# curl_cffi не наследуется от requests.RequestException, поэтому сетевые ошибки
# OLX ловим обоими классами: иначе сбой одной страницы уронил бы весь обход.
NETWORK_ERRORS = (requests.RequestException, impersonated.RequestsError)


def olx_session() -> impersonated.Session:
    session = impersonated.Session(impersonate=IMPERSONATE)
    session.headers.update(HEADERS)
    return session


@dataclass(frozen=True)
class Listing:
    ad_id: str
    url: str
    title: str
    price_kzt: int | None
    description: str = ""
    image_url: str | None = None
    search_url: str = ""
    model: str | None = None
    risk_flags: str = ""
    seller_name: str | None = None
    seller_since: str | None = None
    profile_id: str = "gpu"


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


def text(node) -> str:
    return node.get_text(" ", strip=True) if node else ""


# Цена — это либо группы по три цифры («2 250 000 ₸»), либо одно число («45000 ₸»).
# Строгие тройки не дают склеить номер модели с ценой: в «GT730 6 000 тг»
# захватывается «6 000», а не «730 6 000».
# (?<!\d) обязателен: без него поиск стартует с середины числа и в
# «rx 6800 200 000 тг» захватывает «800 200 000» вместо «200 000».
PRICE_PATTERN = re.compile(r"(?<!\d)(\d{1,3}(?:[\s\u00a0]\d{3})+|\d+)\s*(?:₸|тг\.?|тенге)")


def extract_price(value: str) -> int | None:
    if not value or "$" in value or "usd" in value.lower():
        return None
    match = PRICE_PATTERN.search(value.lower())
    digits = re.sub(r"\D", "", match.group(1)) if match else ""
    return int(digits) if digits else None


def ad_id_from_url(url: str) -> str | None:
    match = re.search(r"-(ID[\w-]+)(?:\.html)?/?$", url)
    return match.group(1) if match else None


def page_url(search_url: str, page_number: int) -> str:
    parts = urlsplit(search_url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    if page_number == 1:
        query.pop("page", None)
    else:
        query["page"] = str(page_number)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def hd_image(url: str | None) -> str | None:
    """Крупная версия фото с OLX CDN.

    В выдаче OLX отдаёт миниатюру «;s=216x152;q=50» — в Telegram она выглядела
    пиксельной кашей. Размер задаётся прямо в адресе, и CDN отдаёт ту же
    картинку в 1000 px (около 100 КБ). Чужие адреса не трогаем.
    """
    if not url or "olxcdn.com" not in url:
        return url
    return re.sub(r";s=\d+x\d+(;q=\d+)?", ";s=1000x750;q=85", url) if ";s=" in url else url + ";s=1000x750;q=85"


def card_title(card, link) -> str:
    """OLX держит заголовок в отдельном h4; у ссылки-обёртки текста нет."""
    for selector in ("h4", "h6", "h5"):
        heading = text(card.select_one(selector))
        if heading:
            return heading
    return link.get("title") or link.get("aria-label") or text(link)


def found_total(soup) -> int | None:
    """Число из «Мы нашли N объявлений»; None — если OLX его не показал."""
    node = soup.select_one('[data-testid="total-count"], [data-testid="listing-count-msg"]')
    match = re.search(r"(\d[\d\s\u00a0]*)", text(node)) if node else None
    return int(re.sub(r"\D", "", match.group(1))) if match else None


def extract_listings(search_url: str, page: str, limit: int) -> list[Listing]:
    soup = BeautifulSoup(page, "html.parser")
    found: dict[str, Listing] = {}
    # На странице два блока listing-grid: первый — результаты поиска, второй —
    # «рекомендации» OLX, случайные свежие объявления со всего сайта. Когда
    # поиск ничего не нашёл (опечатка «1070 it»), первый пуст, и в Telegram
    # летели котята, шины и квартиры. Читаем только первый блок и не больше
    # объявлений, чем OLX написал в «Мы нашли N».
    grids = soup.select('[data-testid="listing-grid"]')
    total = found_total(soup)
    if total == 0:
        return []
    if total is not None:
        limit = min(limit, total)
    scope = grids[0] if grids else soup
    for card in scope.select('[data-cy="l-card"], [data-testid="l-card"], article, li'):
        # Обычные объявления — /d/obyavlenie/…, вакансии — /obyavlenie/rabota/… без /d/.
        link = next((a for a in card.select("a[href]") if "/obyavlenie/" in a.get("href", "")), None)
        if not link:
            continue
        url = urljoin(search_url, link["href"]).split("?")[0]
        ad_id = ad_id_from_url(url)
        if not ad_id:
            continue
        image = card.select_one("img[src], img[data-src]")
        # Цену берём из её собственного узла: в общем тексте карточки она идёт
        # сразу за заголовком, и «iPhone 17 Pro Max 256» + «560 000 тг»
        # склеивалось в 256 560 000 ₸.
        price_node = card.select_one('[data-testid="ad-price"]')
        found.setdefault(ad_id, Listing(
            ad_id, url, card_title(card, link),
            extract_price(text(price_node or card)), image_url=hd_image(image.get("src") or image.get("data-src")) if image else None,
            search_url=search_url,
        ))
        if len(found) >= limit:
            break
    if not found and not grids:  # запасной вариант для изменившейся вёрстки OLX
        for link in soup.select('a[href*="/obyavlenie/"]'):
            url = urljoin(search_url, link["href"]).split("?")[0]
            ad_id = ad_id_from_url(url)
            if ad_id:
                found.setdefault(ad_id, Listing(ad_id, url, link.get("title") or text(link), None, search_url=search_url))
            if len(found) >= limit:
                break
    return list(found.values())


# «Продавец» без имени — заглушка OLX, а не человек с десятками объявлений.
PLACEHOLDER_SELLERS = {"продавец", "частное лицо", "компания"}


def clean_seller_name(raw: str | None) -> str | None:
    """Только имя, без хвоста «на OLX с … Онлайн в 05:22».

    Селектор захватывает весь блок продавца, а время последнего визита в нём
    меняется при каждом обходе. Из-за этого одно и то же лицо выглядело новым
    продавцом каждый раз: 479 «уникальных» на 533 объявления, и предупреждение
    о перекупе не срабатывало никогда.
    """
    if not raw:
        return None
    name = re.split(r"\s+(?:на OLX с|На OLX с|Зарегистрирован|Онлайн)\b", raw, maxsplit=1)[0]
    name = name.strip(" ·,-\u00a0")
    return None if not name or name.casefold() in PLACEHOLDER_SELLERS else name


def fetch_details(session: requests.Session, listing: Listing) -> Listing:
    _started = time.monotonic()
    olx_budget_acquire("watcher", "detail")
    response = session.get(listing.url, timeout=25)
    olx_budget_record("watcher", "detail", response.status_code,
                      ok=response.status_code < 400,
                      latency_ms=int((time.monotonic() - _started) * 1000))
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    description = ""
    for selector in ('[data-cy="ad_description"]', '[data-testid="ad-description"]', '#textContent'):
        description = text(soup.select_one(selector))
        if description:
            break
    if not description:
        meta = soup.select_one('meta[name="description"]')
        description = meta.get("content", "") if meta else ""
    heading = soup.select_one('h1, [data-cy="ad_title"]')
    og_title = soup.select_one('meta[property="og:title"]')
    title = listing.title or text(heading) or (og_title.get("content", "") if og_title else "")
    image = soup.select_one('meta[property="og:image"]')
    price_node = soup.select_one(
        '[data-testid="ad-price-container"], [data-testid="prices-wrapper"], '
        '[data-testid="ad-price"], [data-cy="ad_price"]'
    )
    seller_node = soup.select_one('[data-cy="seller_name"], [data-testid="seller-name"], a[href*="/user/"]')
    seller_name = clean_seller_name(text(seller_node))
    raw_text = soup.get_text(" ", strip=True)
    since = re.search(r"(?:На OLX с|Зарегистрирован(?:а)?)[\s:]+([^|.]{3,40})", raw_text, re.IGNORECASE)
    return Listing(
        listing.ad_id, listing.url, title,
        # Никакого запасного разбора всего текста страницы: он цеплял случайное
        # число из блока похожих объявлений и записывал RTX 2080 по 6 130 000 ₸.
        # Лучше оставить цену пустой — такое объявление просто не пройдёт фильтр.
        extract_price(text(price_node)) or listing.price_kzt,
        description, image.get("content") if image else listing.image_url, listing.search_url,
        seller_name=seller_name, seller_since=since.group(1).strip() if since else None, profile_id=listing.profile_id,
    )


# Кириллица, которой пишут название серии на слух: «ртх 3060», «гтх 1660».
PHONETIC_MODEL = (
    ("ртх", "rtx"), ("ртx", "rtx"), ("ртикс", "rtx"),
    ("гтх", "gtx"), ("гтx", "gtx"), ("гефорс", "geforce"), ("джифорс", "geforce"),
    ("джефорс", "geforce"), ("нвидиа", "nvidia"), ("нвидия", "nvidia"),
)
# Кириллические буквы, неотличимые на вид от латинских: их подставляют
# случайно при переключённой раскладке — «gtх 1660» с кириллической «х».
HOMOGLYPHS = str.maketrans("аеорсухтвкмн", "aeopcyxtbkmh")

# Название серии и номер: «rtx 3060», «rtx3060», «RTX-3060», «3060 ti».
# Обратный порядок («9400 GT») тоже встречается у старых карт.
MODEL_FORWARD = re.compile(
    r"\b(rtx|gtx|gts|gt|rx|r9|r7|r5|hd|arc\s*[ab]|arc)\s*[-–—]?\s*(\d{2,4})\s*(ti|xt|xtx|super)?", re.I)
MODEL_REVERSE = re.compile(r"\b(\d{3,4})\s*(gts|gt)\b", re.I)
# Vega нумеруется без префикса серии: «Vega 56», «Vega 64».
MODEL_VEGA = re.compile(r"\bvega\s*(\d{2})\b", re.I)

# Как показывать серию в столбце «Модель».
SERIES_LABEL = {"gt": "GT", "gts": "GTS", "gtx": "GTX", "rtx": "RTX",
                "rx": "RX", "r9": "R9", "r7": "R7", "r5": "R5",
                "hd": "Radeon HD", "vega": "Vega",
                "arc": "Arc", "arca": "Arc A", "arcb": "Arc B"}
NVIDIA_SERIES = {"gt", "gts", "gtx", "rtx"}


def normalize_model_text(text: str) -> str:
    """Приводит к латинице то, чем пишут модель: раскладка и запись на слух."""
    low = text.casefold()
    for cyrillic, latin in PHONETIC_MODEL:
        low = low.replace(cyrillic, latin)
    return low.translate(HOMOGLYPHS)


def is_nvidia_series(series: tuple[str, int] | None) -> bool:
    return bool(series) and series[0] in NVIDIA_SERIES


def series_label(series: tuple[str, int] | None) -> str | None:
    if not series:
        return None
    prefix, number = series
    # У Intel буква поколения пишется слитно с номером: «Arc A770», не «Arc A 770».
    if prefix in {"arca", "arcb"}:
        return f"Arc {prefix[3].upper()}{number}"
    return f"{SERIES_LABEL.get(prefix, prefix.upper())} {number}"


def detect_series(title: str, known_numbers: object = ()) -> tuple[str, int] | None:
    """Серия и номер из заголовка: ('rtx', 3060). Только заголовок — в описании
    «тянет 1080p» и сравнения с чужими картами дают ложные срабатывания.

    known_numbers — номера моделей NVIDIA из конфига. Нужны для случая, когда
    названия серии в заголовке нет вовсе: без этого списка «Radeon HD 3650»
    получал ярлык RTX 3650, потому что номер подходил по форме.
    """
    normalized = normalize_model_text(title)
    match = MODEL_FORWARD.search(normalized)
    if match:
        prefix = re.sub(r"\s+", "", match.group(1).lower())
        # «Arc A770» и «Arc B580»: буква поколения в префиксе, номер отдельно.
        # У Intel буква поколения — часть названия: «Arc A770», «Arc B580».
        if prefix.startswith("arc"):
            prefix = "arc" + prefix[3:4] if len(prefix) > 3 else "arc"
        return prefix, int(match.group(2))
    match = MODEL_VEGA.search(normalized)
    if match:
        return "vega", int(match.group(1))
    match = MODEL_REVERSE.search(normalized)
    if match:
        return match.group(2).lower(), int(match.group(1))
    # Голый номер без названия серии: «Видеокарта Palit 1660 ti», «Asus 1070 8gb».
    # Серия выводится из номера — у NVIDIA 10xx/16xx это GTX, 20xx и выше RTX.
    for bare in re.finditer(r"(?<!\d)(?<!\dx)(\d{4})(?![\dp])", normalized):
        number = bare.group(1)
        if number not in {str(n) for n in known_numbers}:
            continue
        return ("gtx" if int(number) < 2000 else "rtx"), int(number)
    return None


# Порядок поколений: GT/GTS древнее любой GTX, GTX древнее любой RTX.
# Простая сортировка по имени дала бы «GTX 1050» раньше «GTX 960» — строкой
# «1» меньше «9», хотя карта новее на четыре поколения.
# Сначала NVIDIA по поколениям, затем AMD, затем Intel — внутри по номеру.
SERIES_ORDER = {"gt": 0, "gts": 0, "gtx": 1, "rtx": 2,
                "hd": 3, "r5": 4, "r7": 4, "r9": 4, "rx": 5, "vega": 6,
                "arc": 7, "arca": 7, "arcb": 8}


def series_rank(series: tuple[str, int] | None) -> int | None:
    if not series:
        return None
    prefix, number = series
    return SERIES_ORDER.get(prefix, 0) * 10000 + number


def is_outdated_series(series: tuple[str, int] | None) -> bool:
    """GT и GTS — любые, GTX — только трёхзначные до 900.

    Правило заменяет сотню строк перечисления: GTX 950/960/970/980 остаются
    (вы просили их сохранить), GTX 4xx-8xx и вся GT уходят, а новые древние
    находки вроде «9400 GT» отсекаются сами, без правки конфига.
    """
    if not series:
        return False
    prefix, number = series
    if prefix in {"gt", "gts"}:
        return True
    return prefix == "gtx" and number < 900


def alias_matches(alias: str, title: str, content: str) -> bool:
    """Голый номер модели ищем только в заголовке, остальное — во всём тексте.

    «1080» в описании почти всегда часть «тянет 1080p», и без этого разделения
    любая карта опознавалась бы как GTX 1080 с чужими ценовыми ориентирами.
    """
    alias = alias.casefold().strip()
    if alias.isdigit():
        return model_number_in(alias, title.casefold())
    return alias in content


def assess(listing: Listing, config: dict) -> Listing:
    """Определяет модель, выгодность и риски по настраиваемым правилам."""
    content = f"{listing.title} {listing.description}".casefold()
    gpu_series = bool(config.get("gpu_series_filter", listing.profile_id == "gpu"))
    # Модель берём правилом по заголовку, а не перебором псевдонимов: правило
    # само справляется со слитной записью, дефисом, кириллицей и суффиксом Ti.
    series = detect_series(listing.title or "", config.get("model_number_keywords", ())) if gpu_series else None
    model_name = series_label(series)
    risks = [word for word in config.get("risk_keywords", []) if word.casefold() in content]
    return replace(listing, model=model_name, risk_flags=", ".join(risks))


def price_limit(listing: Listing, config: dict) -> int:
    """Единый потолок для всех объявлений.

    Раньше для распознанной модели брался её normal_max, но поиск устроен по
    вендору, а не по модели: границы моделей остались только для подписи
    «выгодно / нормальная цена». Решает цена и вендор, больше ничего.

    Потолок из /setprice подставляется в config через effective_config(),
    а не читается здесь: evaluate() зовут и пересчёт, и тесты, куда Storage
    не передаётся, и параметр оставался бы незаполненным.
    """
    return int(config["max_price_kzt"])


PERSONAL_SETTING_KEYS = (
    "poll_interval_seconds", "max_pages_per_search", "page_delay_seconds",
    "max_candidates_per_search", "missing_cycles_before_gone", "daily_summary_time",
    "notify_existing_on_first_run", "max_price_kzt", "search_urls",
    "required_any_keywords", "foreign_vendor_keywords", "model_number_keywords",
    "outdated_keywords", "mining_keywords", "hard_excluded_keywords",
    "excluded_any_keywords", "risk_keywords", "models",
)


def _load_json_meta(storage: Storage, key: str, expected_type: type):
    raw = storage.setting(key, "")
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, expected_type) else None
    except ValueError:
        logging.warning("Повреждённый JSON в настройке %s — игнорирую", key)
        return None


def merge_profile(base: dict, profile: dict) -> dict:
    """Объединяет базовый конфиг с настройками профиля без утечки GPU-стоп-слов."""
    merged = {**base, **profile}
    is_gpu = profile.get("id") == "gpu"
    merged.setdefault("gpu_series_filter", is_gpu)
    if not is_gpu:
        for key in ("foreign_vendor_keywords", "model_number_keywords",
                    "outdated_keywords", "mining_keywords", "models", "hard_excluded_keywords"):
            if key not in profile:
                merged[key] = []
    return merged


def effective_config(config: dict, storage: Storage) -> dict:
    """Конфиг с учётом настроек из БД (панель управления, /setprice, /menu)."""
    merged = dict(config or {})
    overrides = _load_json_meta(storage, "personal_settings", dict)
    if overrides:
        for key in PERSONAL_SETTING_KEYS:
            if key in overrides:
                merged[key] = overrides[key]

    override_price = storage.setting("override_max_price", "")
    if override_price:
        try:
            merged["max_price_kzt"] = int(override_price)
        except ValueError:
            logging.warning("Ненадёжное значение override_max_price=%r, беру из конфига", override_price)

    base_profiles = [dict(p) for p in merged.get("profiles", []) if isinstance(p, dict) and p.get("id")]
    if not base_profiles:
        base_profiles = [{"id": "gpu", "name": "Видеокарты", "enabled": True}]
    by_id = {p["id"]: p for p in base_profiles}
    order = [p["id"] for p in base_profiles]

    custom_profiles = _load_json_meta(storage, "personal_profiles", list)
    if custom_profiles:
        for p in custom_profiles:
            if not isinstance(p, dict) or not p.get("id"):
                continue
            pid = str(p["id"])
            if pid in by_id:
                by_id[pid] = {**by_id[pid], **p}
            else:
                by_id[pid] = dict(p)
                order.append(pid)

    profiles = []
    for pid in order:
        p = dict(by_id[pid])
        p.setdefault("gpu_series_filter", pid == "gpu")
        flag = storage.setting(f"profile_enabled:{pid}", "")
        if flag in {"0", "1"}:
            p["enabled"] = flag == "1"
        else:
            p["enabled"] = bool(p.get("enabled", True))
        profiles.append(p)
    merged["profiles"] = profiles
    return merged


def model_number_in(number: str, title: str) -> bool:
    """Номер модели в заголовке, но не часть разрешения экрана.

    Отбрасывает «1920x1080» и «1080p», не задевая «gtx1660» и «1050ti»:
    перед номером запрещена связка «цифра + x», после — цифра или «p».
    Ни один суффикс NVIDIA с «p» не начинается, а «1080p» встречается часто.
    """
    return re.search(rf"(?<!\d)(?<!\dx){re.escape(number)}(?![\dp])", title) is not None


def is_mining_card(listing: Listing, config: dict) -> bool:
    """Карта без видеовыходов: P106/P104, CMP 30HX-90HX и подобные.

    Формально это NVIDIA и фильтр она проходит, но для игр непригодна.
    Не отсеиваем — помечаем, чтобы в панели был отдельный экран.
    Ищем по заголовку: в описании игровой карты «аналог P106» встречается
    как сравнение.
    """
    title = (listing.title or "").casefold()
    return any(word.casefold() in title for word in config.get("mining_keywords", []))


def evaluate(listing: Listing, config: dict) -> str:
    """Причина отсева или пустая строка, если объявление проходит.

    Единственное место, где решается судьба объявления: и боевой цикл, и
    --debug зовут именно его. Раньше условия были выписаны в двух местах
    по-разному, и отладка показывала не то, что реально уходило в Telegram.
    """
    content = f"{listing.title} {listing.description}".casefold()
    title = (listing.title or "").casefold()
    for word in config.get("hard_excluded_keywords", []):
        if word.casefold() in content:
            return f"стоп-слово: {word}"
    # Все эти правила смотрят ТОЛЬКО заголовок. В описании настоящей карты
    # и «вентилятор», и сравнение с Radeon, и упоминание старой GT встречаются
    # сплошь и рядом — по описанию сюда протекала 21 чужая карта и терялось
    # около 60 своих. Товар всегда называет себя в заголовке.
    gpu_series = bool(config.get("gpu_series_filter", listing.profile_id == "gpu"))
    model_nums = config.get("model_number_keywords") or []
    series = detect_series(listing.title or "", model_nums) if gpu_series else None
    if gpu_series and is_outdated_series(series):
        return f"устаревшая серия: {series_label(series)}"
    for key, label in (("excluded_any_keywords", "комплектующая"),
                       ("outdated_keywords", "устаревшая серия")):
        for word in config.get(key, []):
            if word.casefold() in title:
                return f"{label}: {word}"
    # У чужого вендора есть поблажка: если в заголовке есть и наше ключевое
    # слово, это сборный лот вроде «GTX 660Ti / R9 270X» — такое оставляем.
    req_words = config.get("required_any_keywords") or []
    if not any(word.casefold() in title for word in req_words):
        for word in config.get("foreign_vendor_keywords", []):
            if word.casefold() in title:
                return f"другой вендор: {word}"
    # Вендор ищем по всему тексту, голый номер модели — только в заголовке.
    # «Видеокарта Palit 1660 ti» не содержит ни nvidia, ни geforce, и без этой
    # проверки терялись 34 обычные карты. В описании номер брать нельзя:
    # «тянет 1080p» есть почти везде. Если ключевые слова не заданы, пропускаем.
    if req_words or model_nums or gpu_series:
        if (not any(word.casefold() in content for word in req_words)
                and not any(model_number_in(str(number), title) for number in model_nums)
                and not is_nvidia_series(series)):
            return "нет ключевого слова"
    if listing.price_kzt is None:
        return "цена не распознана"
    limit = price_limit(listing, config)
    if listing.price_kzt > limit:
        return f"дороже потолка {limit:,} ₸"
    return ""


def price_label(listing: Listing, config: dict) -> str:
    model = next((item for item in config.get("models", []) if item.get("name") == listing.model), None)
    if not model or listing.price_kzt is None:
        return ""
    excellent, normal = int(model["excellent_max"]), int(model["normal_max"])
    if listing.price_kzt <= excellent:
        discount = round((normal - listing.price_kzt) / normal * 100)
        return f"🔥 Выгодно: примерно на {discount}% ниже вашего ориентира {normal:,} ₸"
    if listing.price_kzt <= normal:
        return f"✅ Нормальная цена для {listing.model} (ориентир до {normal:,} ₸)"
    return f"💸 Выше вашего ориентира {normal:,} ₸"


class Storage:
    """SQLite-хранилище. Каждому потоку — отдельное соединение."""
    def __init__(self, path: Path = STATE_PATH) -> None:
        path.parent.mkdir(exist_ok=True)
        self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS ads (
              ad_id TEXT PRIMARY KEY, url TEXT NOT NULL, title TEXT, description TEXT,
              price_kzt INTEGER, image_url TEXT, search_url TEXT, status TEXT NOT NULL DEFAULT 'new',
              first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL, telegram_message_id INTEGER,
              model TEXT, risk_flags TEXT, seller_name TEXT, seller_since TEXT, deal_status TEXT NOT NULL DEFAULT 'new'
              , profile_id TEXT NOT NULL DEFAULT 'gpu', reject_reason TEXT NOT NULL DEFAULT '',
              is_mining INTEGER NOT NULL DEFAULT 0,
              missing_cycles INTEGER NOT NULL DEFAULT 0, is_gone INTEGER NOT NULL DEFAULT 0,
              model_rank INTEGER
            );
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY AUTOINCREMENT, ad_id TEXT NOT NULL, created_at INTEGER NOT NULL, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS price_history (id INTEGER PRIMARY KEY AUTOINCREMENT, ad_id TEXT NOT NULL, recorded_at INTEGER NOT NULL, price_kzt INTEGER);
            CREATE TABLE IF NOT EXISTS errors (
              id INTEGER PRIMARY KEY AUTOINCREMENT, occurred_at INTEGER NOT NULL,
              context TEXT NOT NULL, ad_id TEXT, url TEXT, error TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ads_status_price ON ads(status, price_kzt);
            CREATE INDEX IF NOT EXISTS errors_occurred_at ON errors(occurred_at DESC);
        """)
        existing = {row[1] for row in self.connection.execute("PRAGMA table_info(ads)")}
        for name, definition in {
            "model": "TEXT", "risk_flags": "TEXT", "seller_name": "TEXT", "seller_since": "TEXT",
            "deal_status": "TEXT NOT NULL DEFAULT 'new'",
            "profile_id": "TEXT NOT NULL DEFAULT 'gpu'",
            "reject_reason": "TEXT NOT NULL DEFAULT ''",
            "is_mining": "INTEGER NOT NULL DEFAULT 0",
            "missing_cycles": "INTEGER NOT NULL DEFAULT 0",
            "is_gone": "INTEGER NOT NULL DEFAULT 0",
            "model_rank": "INTEGER",
        }.items():
            if name not in existing:
                self.connection.execute(f"ALTER TABLE ads ADD COLUMN {name} {definition}")
        # Миграция от ранней версии: не присылаем ранее увиденные объявления повторно.
        old_seen = self.connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='seen'"
        ).fetchone()
        if old_seen:
            self.connection.execute(
                "INSERT OR IGNORE INTO ads(ad_id,url,status,first_seen,last_seen) "
                "SELECT ad_id, '', 'ignored', first_seen, first_seen FROM seen"
            )
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()

    def has(self, ad_id: str) -> bool:
        return self.connection.execute("SELECT 1 FROM ads WHERE ad_id=?", (ad_id,)).fetchone() is not None

    def add_baseline(self, listing: Listing) -> None:
        now = int(time.time())
        self.connection.execute(
            "INSERT OR IGNORE INTO ads(ad_id,url,title,price_kzt,image_url,search_url,status,first_seen,last_seen) "
            "VALUES(?,?,?,?,?,?, 'ignored', ?, ?)",
            (listing.ad_id, listing.url, listing.title, listing.price_kzt, listing.image_url, listing.search_url, now, now),
        )
        self.connection.commit()

    def add_new(self, listing: Listing, reject_reason: str = "", is_mining: bool = False,
                model_rank: int | None = None) -> None:
        now = int(time.time())
        self.connection.execute(
            "INSERT INTO ads(ad_id,url,title,description,price_kzt,image_url,search_url,status,first_seen,last_seen,model,risk_flags,seller_name,seller_since,profile_id,reject_reason,is_mining,model_rank) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (listing.ad_id, listing.url, listing.title, listing.description, listing.price_kzt, listing.image_url,
             listing.search_url, 'new', now, now, listing.model, listing.risk_flags, listing.seller_name, listing.seller_since, listing.profile_id, reject_reason, int(is_mining), model_rank),
        )
        self.connection.execute("INSERT INTO price_history(ad_id,recorded_at,price_kzt) VALUES(?,?,?)", (listing.ad_id, now, listing.price_kzt))
        self.connection.commit()

    def set_message_id(self, ad_id: str, message_id: int) -> None:
        self.connection.execute("UPDATE ads SET telegram_message_id=? WHERE ad_id=?", (message_id, ad_id))
        self.connection.commit()

    def set_status(self, ad_id: str, status: str) -> sqlite3.Row | None:
        row = self.connection.execute("SELECT * FROM ads WHERE ad_id=?", (ad_id,)).fetchone()
        if row:
            self.connection.execute("UPDATE ads SET status=?, last_seen=? WHERE ad_id=?", (status, int(time.time()), ad_id))
            self.connection.commit()
        return row

    def favorites(self, limit: int = 30) -> list[sqlite3.Row]:
        return self.connection.execute(
            "SELECT * FROM ads WHERE status='interested' ORDER BY price_kzt IS NULL, price_kzt, first_seen DESC LIMIT ?", (limit,)
        ).fetchall()

    def set_deal_status(self, ad_id: str, status: str) -> None:
        self.connection.execute("UPDATE ads SET deal_status=?, last_seen=? WHERE ad_id=?", (status, int(time.time()), ad_id))
        self.connection.commit()

    def add_note(self, ad_id: str, body: str) -> None:
        self.connection.execute("INSERT INTO notes(ad_id,created_at,body) VALUES(?,?,?)", (ad_id, int(time.time()), body))
        self.connection.commit()

    def note_for(self, ad_id: str) -> str | None:
        row = self.connection.execute("SELECT body FROM notes WHERE ad_id=? ORDER BY id DESC LIMIT 1", (ad_id,)).fetchone()
        return row["body"] if row else None

    def seller_count(self, seller_name: str | None) -> int:
        if not seller_name:
            return 0
        return self.connection.execute("SELECT COUNT(*) FROM ads WHERE seller_name=?", (seller_name,)).fetchone()[0]

    def observe_price(self, listing: Listing) -> tuple[int, int] | None:
        """Возвращает (старая, новая), только если цена стала ниже."""
        row = self.connection.execute("SELECT price_kzt,status FROM ads WHERE ad_id=?", (listing.ad_id,)).fetchone()
        if not row:
            return None
        old, current = row["price_kzt"], listing.price_kzt
        # search_url переписываем на текущий: иначе объявления, добавленные при
        # прежней ссылке (без радиуса), навсегда выпали бы из подметания снятых —
        # оно считает только по ссылкам, пройденным в этом цикле.
        self.connection.execute(
            "UPDATE ads SET last_seen=?, title=COALESCE(NULLIF(?,''),title), "
            "url=COALESCE(NULLIF(?,''),url), search_url=COALESCE(NULLIF(?,''),search_url) "
            "WHERE ad_id=?",
            (int(time.time()), listing.title, listing.url, listing.search_url, listing.ad_id))
        if current is not None and current != old:
            self.connection.execute("UPDATE ads SET price_kzt=? WHERE ad_id=?", (current, listing.ad_id))
            self.connection.execute("INSERT INTO price_history(ad_id,recorded_at,price_kzt) VALUES(?,?,?)", (listing.ad_id, int(time.time()), current))
        self.connection.commit()
        return (old, current) if old is not None and current is not None and current < old and row["status"] != "ignored" else None

    def url_has_history(self, search_url: str) -> bool:
        return self.connection.execute(
            "SELECT 1 FROM ads WHERE search_url=? LIMIT 1", (search_url,)).fetchone() is not None

    def sweep_missing(self, search_urls: list[str], seen: set[str], limit: int) -> int:
        """Отмечает снятыми объявления, пропавшие из выдачи на несколько обходов.

        Считаем только по тем ссылкам, которые в этом цикле дочитались до конца:
        оборванный обход иначе объявил бы снятой половину базы.
        """
        if not search_urls or not seen:
            return 0
        marks = ",".join("?" * len(search_urls))
        ids = ",".join("?" * len(seen))
        params = list(search_urls) + list(seen)
        self.connection.execute(
            f"UPDATE ads SET missing_cycles=missing_cycles+1 "
            f"WHERE search_url IN ({marks}) AND ad_id NOT IN ({ids})", params)
        self.connection.execute(
            f"UPDATE ads SET missing_cycles=0, is_gone=0 WHERE ad_id IN ({ids})", list(seen))
        gone = self.connection.execute(
            "UPDATE ads SET is_gone=1 WHERE missing_cycles>=? AND is_gone=0", (limit,)).rowcount
        self.connection.commit()
        return gone

    def get_offset(self) -> int | None:
        row = self.connection.execute("SELECT value FROM meta WHERE key='telegram_offset'").fetchone()
        return int(row["value"]) if row else None

    def set_offset(self, offset: int) -> None:
        self.connection.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('telegram_offset',?)", (str(offset),))
        self.connection.commit()

    def setting(self, key: str, default: str = "") -> str:
        row = self.connection.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.connection.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, value)); self.connection.commit()

    def record_error(self, context: str, error: Exception, listing: Listing | None = None) -> None:
        self.connection.execute(
            "INSERT INTO errors(occurred_at,context,ad_id,url,error) VALUES(?,?,?,?,?)",
            (int(time.time()), context, listing.ad_id if listing else None,
             listing.url if listing else None, str(error)),
        )
        self.connection.commit()


def telegram_request(token: str, method: str, _retry: bool = True, **data: object) -> dict:
    response = requests.post(f"https://api.telegram.org/bot{token}/{method}", data=data, timeout=35)
    # Описание ошибки Telegram отдаёт в теле и при 4xx. raise_for_status() его
    # терял: «message is not modified» и «bot was blocked by the user»
    # выглядели одинаково — голым «400/403 Client Error».
    try:
        result = response.json()
    except ValueError:
        response.raise_for_status()
        raise
    if not result.get("ok"):
        # 429 — Telegram просит подождать (всплеск рассылки или уведомлений).
        # Один повтор после паузы, но не дольше 30 секунд: длиннее держать
        # поток опроса нельзя, лучше пропустить одно сообщение.
        retry_after = (result.get("parameters") or {}).get("retry_after")
        if response.status_code == 429 and retry_after and _retry:
            time.sleep(min(int(retry_after), 30))
            return telegram_request(token, method, _retry=False, **data)
        raise requests.RequestException(
            f"{response.status_code}: {result.get('description', 'Ошибка Telegram API')}")
    return result


def safe_error(error: Exception) -> str:
    """Не допускает утечку токена бота в консоль или файл логов."""
    return re.sub(r"bot\d+:[A-Za-z0-9_-]+", "bot<redacted>", str(error))


def favorite_text(storage: Storage) -> str:
    rows = storage.favorites()
    if not rows:
        return "В избранном пока нет объявлений. Нажимайте «Интересует» под подходящими вариантами."
    lines = ["<b>Избранное — от дешёвых к дорогим</b>"]
    for index, row in enumerate(rows, start=1):
        price = f"{row['price_kzt']:,} ₸" if row["price_kzt"] is not None else "цена не распознана"
        note = storage.note_for(row["ad_id"])
        details = f" · {html.escape(row['deal_status'] or 'new')}"
        if note:
            details += f"\n📝 {html.escape(note[:120])}"
        lines.append(f"{index}. <b>{html.escape(row['title'] or 'Без названия')}</b> — {price}{details}\n<a href=\"{html.escape(row['url'], quote=True)}\">Открыть OLX</a>")
    return "\n\n".join(lines)


def daily_summary_text(storage: Storage) -> str:
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    new = storage.connection.execute("SELECT COUNT(*) FROM ads WHERE first_seen>=?", (int(today),)).fetchone()[0]
    passed = storage.connection.execute("SELECT COUNT(*) FROM ads WHERE first_seen>=? AND telegram_message_id IS NOT NULL", (int(today),)).fetchone()[0]
    favorites = storage.connection.execute("SELECT COUNT(*) FROM ads WHERE status='interested'").fetchone()[0]
    cheap = storage.connection.execute("SELECT title,price_kzt,url FROM ads WHERE telegram_message_id IS NOT NULL AND price_kzt IS NOT NULL ORDER BY price_kzt LIMIT 5").fetchall()
    models = storage.connection.execute("SELECT COALESCE(model,'Не определена') m,COUNT(*) c FROM ads WHERE first_seen>=? GROUP BY m ORDER BY c DESC LIMIT 5", (int(today),)).fetchall()
    cheap_text = "\n".join(f"• {html.escape(r['title'] or '—')} — {r['price_kzt']:,} ₸" for r in cheap) or "нет"
    model_text = ", ".join(f"{html.escape(r['m'])}: {r['c']}" for r in models) or "нет"
    return f"<b>📊 Ежедневная сводка</b>\nНовых: <b>{new}</b>\nПрошли фильтры: <b>{passed}</b>\nВ избранном: <b>{favorites}</b>\n\n<b>5 самых дешёвых:</b>\n{cheap_text}\n\n<b>Чаще встречались:</b> {model_text}"


def daily_summary_loop(token: str, chat_id: str, config: dict, stop: threading.Event) -> None:
    storage = Storage()
    try:
        while not stop.wait(20):
            # Проверяем напоминания
            now_ts = int(time.time())
            reminders = storage.connection.execute(
                "SELECT key, value FROM meta WHERE key LIKE 'reminder:%'").fetchall()
            for row in reminders:
                data = json.loads(row["value"])
                if now_ts >= data["fire_at"]:
                    try:
                        text_msg = f"⏰ <b>Напоминание</b>\n{html.escape(data.get('title', data['ad_id'])[:80])}"
                        if data.get("url"):
                            text_msg += f"\n<a href=\"{html.escape(data['url'], quote=True)}\">Открыть объявление</a>"
                        telegram_request(token, "sendMessage", chat_id=data["chat_id"],
                                         text=text_msg, parse_mode="HTML")
                    except requests.RequestException as error:
                        logging.warning("Не удалось отправить напоминание: %s", safe_error(error))
                    storage.connection.execute("DELETE FROM meta WHERE key=?", (row["key"],))
                    storage.connection.commit()
            now = datetime.now()
            # Раньше сравнивалась строка «%H:%M» при опросе раз в 20 секунд:
            # стоило потоку задержаться, минута проскакивала и сводки за день
            # не было вовсе. Теперь шлём, как только нужное время наступило.
            target = effective_config(load_config(), storage).get("daily_summary_time", config.get("daily_summary_time", "21:00"))
            hours, _, minutes = str(target).partition(":")
            if (now.hour, now.minute) < (int(hours), int(minutes)):
                continue
            marker = now.strftime("%Y-%m-%d")
            row = storage.connection.execute("SELECT value FROM meta WHERE key='daily_summary_date'").fetchone()
            if row and row["value"] == marker:
                continue
            try:
                telegram_request(token, "sendMessage", chat_id=chat_id, text=daily_summary_text(storage), parse_mode="HTML")
                storage.connection.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('daily_summary_date',?)", (marker,)); storage.connection.commit()
                logging.info("Ежедневная сводка отправлена")
            except requests.RequestException as error:
                logging.warning("Не удалось отправить сводку: %s", safe_error(error))
    finally:
        storage.close()


def listing_caption(listing: Listing, config: dict, storage: Storage) -> str:
    price = f"{listing.price_kzt:,} ₸" if listing.price_kzt is not None else "не распознана"
    extras = [item for item in [f"Модель: <b>{html.escape(listing.model)}</b>" if listing.model else "", price_label(listing, config)] if item]
    if listing.risk_flags:
        extras.append(f"⚠️ Риски в описании: {html.escape(listing.risk_flags)}")
    if is_mining_card(listing, config):
        extras.append("⛏ Майнинговая карта: видеовыходов нет, для игр непригодна")
    if listing.seller_name:
        count = storage.seller_count(listing.seller_name)
        seller = f"Продавец: {html.escape(listing.seller_name)}"
        if listing.seller_since:
            seller += f" · на OLX с {html.escape(listing.seller_since)}"
        if count >= 3:
            seller += f" · ⚠️ {count} объявлений в базе"
        extras.append(seller)
    return (
        f"<b>{html.escape(listing.title or 'Новое объявление')}</b>\n"
        f"Цена: <b>{price}</b>\n" + "\n".join(extras) + f"\n\n{html.escape(listing.description[:450])}\n\n"
        f'<a href="{html.escape(listing.url, quote=True)}">Открыть объявление на OLX</a>'
    )


def notify(token: str, chat_id: str, listing: Listing, storage: Storage, config: dict) -> None:
    keyboard = json.dumps({"inline_keyboard": [[
        {"text": "✅ Интересует", "callback_data": f"i:{listing.ad_id}"},
        {"text": "🚫 Не интересует", "callback_data": f"n:{listing.ad_id}"},
    ]]}, ensure_ascii=False)
    caption = listing_caption(listing, config, storage)
    payload = {"chat_id": chat_id, "caption": caption, "parse_mode": "HTML", "reply_markup": keyboard}
    result: dict
    if listing.image_url:
        try:
            result = telegram_request(token, "sendPhoto", **payload, photo=listing.image_url)
        except requests.RequestException as error:
            logging.warning("Фото не отправлено (%s); отправляю карточку без фото", error)
            result = telegram_request(token, "sendMessage", chat_id=chat_id, text=caption, parse_mode="HTML", reply_markup=keyboard)
    else:
        result = telegram_request(token, "sendMessage", chat_id=chat_id, text=caption, parse_mode="HTML", reply_markup=keyboard)
    storage.set_message_id(listing.ad_id, result["result"]["message_id"])


def notify_price_drop(token: str, chat_id: str, listing: Listing, old_price: int, new_price: int) -> None:
    telegram_request(
        token, "sendMessage", chat_id=chat_id, parse_mode="HTML", disable_web_page_preview=True,
        text=(f"📉 <b>Цена снизилась</b>\n{html.escape(listing.title)}\n"
              f"<s>{old_price:,} ₸</s> → <b>{new_price:,} ₸</b>\n"
              f'<a href="{html.escape(listing.url, quote=True)}">Открыть объявление</a>'),
    )


def handle_search(token: str, storage: Storage, message: dict) -> None:
    """Поиск объявлений в базе: /search rtx 4070"""
    chat_id = message["chat"]["id"]
    query = message.get("text", "")[len("/search"):].strip()
    if not query:
        telegram_request(token, "sendMessage", chat_id=chat_id,
                         text="Использование: <code>/search rtx 4070</code>\nИщет по заголовку, модели и продавцу.",
                         parse_mode="HTML")
        return
    # Снятые с публикации не показываем: по ним уже ничего не купить, а в
    # выдаче они занимали половину списка. Смотреть их можно в панели.
    where = ("(title LIKE ? OR model LIKE ? OR seller_name LIKE ?) "
             "AND reject_reason = '' AND is_gone = 0")
    params = (f"%{query}%",) * 3
    total = storage.connection.execute(
        f"SELECT COUNT(*) FROM ads WHERE {where}", params).fetchone()[0]
    rows = storage.connection.execute(
        f"SELECT * FROM ads WHERE {where} ORDER BY price_kzt IS NULL, price_kzt LIMIT 15",
        params).fetchall()
    if not rows:
        gone = storage.connection.execute(
            "SELECT COUNT(*) FROM ads WHERE (title LIKE ? OR model LIKE ? OR seller_name LIKE ?) "
            "AND is_gone = 1", params).fetchone()[0]
        tail = f"\nСнятых с публикации по этому запросу: {gone}." if gone else ""
        telegram_request(token, "sendMessage", chat_id=chat_id,
                         text=f"По запросу «{html.escape(query)}» ничего не найдено.{tail}")
        return
    # Раньше в заголовке стояло len(rows) — то есть всегда «15», сколько бы
    # объявлений ни нашлось. Показываем и найденное, и показанное.
    header = f"<b>🔍 «{html.escape(query)}» — найдено {total}</b>"
    if total > len(rows):
        header += f", показаны {len(rows)} самых дешёвых"
    lines = [header]
    for i, r in enumerate(rows, 1):
        price = f"{r['price_kzt']:,} ₸" if r["price_kzt"] else "цена не распознана"
        model = f" · {html.escape(r['model'])}" if r["model"] else ""
        mining = " ⛏" if r["is_mining"] else ""
        lines.append(f"{i}. <b>{price}</b>{model}{mining}\n<a href=\"{html.escape(r['url'], quote=True)}\">{html.escape((r['title'] or '—')[:60])}</a>")
    telegram_request(token, "sendMessage", chat_id=chat_id, text="\n".join(lines),
                     parse_mode="HTML", disable_web_page_preview=True)


def handle_setprice(token: str, storage: Storage, message: dict) -> None:
    """Изменение потолка цены на лету: /setprice 80000"""
    chat_id = message["chat"]["id"]
    arg = message.get("text", "")[len("/setprice"):].strip()
    if not arg:
        current = storage.setting("override_max_price", "")
        eff = effective_config(load_config(), storage)
        config_price = eff.get("max_price_kzt", "?")
        info = f"Текущий потолок: <b>{current or config_price} ₸</b>"
        if current:
            info += " (переопределён)"
        telegram_request(token, "sendMessage", chat_id=chat_id,
                         text=f"{info}\nИспользование: <code>/setprice 80000</code> или <code>/setprice reset</code>",
                         parse_mode="HTML")
        return
    if arg.lower() in {"reset", "сброс"}:
        storage.set_setting("override_max_price", "")
        telegram_request(token, "sendMessage", chat_id=chat_id, text="Потолок цены сброшен к значению из config.yaml.")
        return
    try:
        value = int(arg.replace(" ", "").replace("\u00a0", ""))
    except ValueError:
        telegram_request(token, "sendMessage", chat_id=chat_id, text="Укажите число, например: /setprice 80000")
        return
    storage.set_setting("override_max_price", str(value))
    telegram_request(token, "sendMessage", chat_id=chat_id,
                     text=f"✅ Новый потолок цены: <b>{value:,} ₸</b>\n"
                          f"Подействует со следующего обхода. Уже сохранённые объявления "
                          f"пересчитываются командой <code>--backfill-reasons</code>.",
                     parse_mode="HTML")


def handle_remind(token: str, storage: Storage, message: dict) -> None:
    """Напоминание: /remind ID2345 2d или /remind URL 3h"""
    chat_id = message["chat"]["id"]
    parts = message.get("text", "")[len("/remind"):].strip().split()
    if len(parts) < 2:
        telegram_request(token, "sendMessage", chat_id=chat_id,
                         text="Использование: <code>/remind ID... 2d</code>\n"
                              "Время: 1h, 2d, 30m. Напоминание придёт через указанный срок.",
                         parse_mode="HTML")
        return
    target, delay_str = parts[0], parts[1]
    # Parse delay
    match = re.match(r"(\d+)\s*(m|h|d|м|ч|д)", delay_str, re.I)
    if not match:
        telegram_request(token, "sendMessage", chat_id=chat_id, text="Не понял время. Примеры: 30m, 2h, 1d")
        return
    amount, unit = int(match.group(1)), match.group(2).lower()
    multiplier = {"m": 60, "h": 3600, "d": 86400, "м": 60, "ч": 3600, "д": 86400}
    fire_at = int(time.time()) + amount * multiplier[unit]
    # Resolve ad_id
    ad_id = target if target.startswith("ID") else ad_id_from_url(target)
    if not ad_id:
        ad_id = target  # try as-is
    row = storage.connection.execute("SELECT title,url FROM ads WHERE ad_id=?", (ad_id,)).fetchone()
    title = row["title"] if row else ad_id
    storage.connection.execute(
        "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
        (f"reminder:{ad_id}:{fire_at}", json.dumps({"chat_id": str(chat_id), "ad_id": ad_id,
         "title": title, "url": row["url"] if row else "", "fire_at": fire_at})))
    storage.connection.commit()
    when = datetime.fromtimestamp(fire_at).strftime("%d.%m %H:%M")
    telegram_request(token, "sendMessage", chat_id=chat_id,
                     text=f"⏰ Напоминание установлено на {when}\n{html.escape(title[:80])}", parse_mode="HTML")


# Список для меню команд Telegram: по нажатию «/» клиент показывает его
# подсказкой. Имена только латиницей в нижнем регистре — таково требование
# API, поэтому синоним «/избранное» сюда не попадает, хотя и работает.
BOT_COMMANDS = [
    {"command": "menu", "description": "Панель управления"},
    {"command": "favorites", "description": "Избранное — от дешёвых к дорогим"},
    {"command": "search", "description": "Поиск по базе: /search rtx 3060"},
    {"command": "setprice", "description": "Потолок цены: /setprice 80000"},
    {"command": "remind", "description": "Напомнить об объявлении: /remind ID… 2d"},
    {"command": "help", "description": "Что умеет бот"},
    {"command": "users", "description": "Пользователи публичного режима"},
    {"command": "grant", "description": "Продлить доступ: /grant ID 30"},
]

HELP_TEXT = (
    "<b>Команды</b>\n"
    "/search &lt;запрос&gt; — поиск по заголовку, модели и продавцу\n"
    "/setprice &lt;сумма&gt; — потолок цены; <code>reset</code> вернёт значение из конфига\n"
    "/remind &lt;ID или ссылка&gt; &lt;срок&gt; — напоминание, срок вида 30m, 2h, 1d\n"
    "/favorites — избранное от дешёвых к дорогим\n"
    "/menu — кнопки: пауза, профили, сводка, избранное\n\n"
    "<b>Публичный режим</b>\n"
    "/users — пользователи и сроки доступа\n"
    "/grant &lt;ID или @username&gt; &lt;дни&gt; — продлить доступ\n"
    "Ссылка на выдачу OLX — следить за ней самому; /list — мои поиски"
)


# Сделка идёт по шагам, поэтому и кнопки показываются по шагам: только
# следующий разумный ход и способ отказаться. Прежняя сетка из шести кнопок
# показывала всё сразу и не давала понять, на чём вы остановились.
# Значения статусов оставлены прежними — по ним фильтрует панель.
DEAL_FLOW = {
    "new": [("✉️ Написал продавцу", "написал"), ("🗄 В архив", "архив")],
    "позвонить": [("✉️ Написал продавцу", "написал"), ("🗄 В архив", "архив")],
    "написал": [("🤝 Договорился", "договорился"), ("❌ Не сложилось", "архив")],
    "договорился": [("✅ Купил", "купил"), ("❌ Не сложилось", "архив")],
    "купил": [("🗄 В архив", "архив")],
    "архив": [("↩️ Вернуть в работу", "new")],
}
DEAL_LABEL = {
    "new": "не начато", "позвонить": "звонок", "написал": "написал продавцу",
    "договорился": "договорился", "купил": "куплено", "архив": "в архиве",
}


def deal_keyboard(ad_id: str, deal_status: str) -> dict:
    """Следующий шаг сделки плюс строка с текущим состоянием."""
    steps = DEAL_FLOW.get(deal_status or "new", DEAL_FLOW["new"])
    label = DEAL_LABEL.get(deal_status or "new", deal_status or "не начато")
    return {"inline_keyboard": [
        [{"text": text, "callback_data": f"d:{ad_id}:{value}"} for text, value in steps],
        # Первая кнопка — просто индикатор: нажатие переставляет тот же статус,
        # то есть ничего не меняет, зато состояние видно, не открывая панель.
        [{"text": f"● Сейчас: {label}", "callback_data": f"d:{ad_id}:{deal_status or 'new'}"},
         {"text": "📝 Заметка", "callback_data": f"note:{ad_id}"}],
    ]}


def register_commands(token: str, owner_ids: set[str] = frozenset(), public: bool = False) -> None:
    """Регистрирует меню команд, чтобы Telegram подсказывал их по «/».

    В публичном режиме общее меню — команды для посторонних, а полное меню
    владельца ставится только на его чаты: иначе каждый пользователь видел
    бы /favorites и /grant, которые ему не ответят.

    Сбой здесь не должен мешать обходу: подсказки — удобство, а не условие
    работы, поэтому ошибка только пишется в лог.
    """
    import olx_feed
    try:
        if not public:
            telegram_request(token, "setMyCommands",
                             commands=json.dumps(BOT_COMMANDS, ensure_ascii=False))
        else:
            telegram_request(token, "setMyCommands",
                             commands=json.dumps(olx_feed.PUBLIC_COMMANDS, ensure_ascii=False))
            extra = [c for c in olx_feed.PUBLIC_COMMANDS if c["command"] in {"list", "discount", "status"}]
            for owner in owner_ids:
                telegram_request(token, "setMyCommands",
                                 commands=json.dumps(BOT_COMMANDS + extra, ensure_ascii=False),
                                 scope=json.dumps({"type": "chat", "chat_id": int(owner)}))
        logging.info("Меню команд Telegram обновлено")
    except (requests.RequestException, ValueError) as error:
        logging.warning("Не удалось обновить меню команд: %s", safe_error(error))


def update_chat_id(update: dict) -> str:
    callback = update.get("callback_query")
    message = callback.get("message", {}) if callback else update.get("message", {})
    return str(message.get("chat", {}).get("id", ""))


def handle_update(token: str, storage: Storage, update: dict, allowed_chat_id: str,
                  config: dict | None = None) -> None:
    import olx_feed
    # Владельческие команды — только владельцу. Без этой проверки любой, кто
    # узнал username бота, мог отправить /favorites и увидеть чужое избранное
    # с заметками или поставить мониторинг на паузу через /start.
    # Посторонним доступен лишь публичный режим (свои поиски по ссылкам),
    # и то если он включён в config.yaml.
    owner_ids = {cid.strip() for cid in str(allowed_chat_id).split(",")}
    # Оплата Stars: pre_checkout_query приходит без чата, поэтому разбираем его
    # раньше проверки отправителя, иначе он ушёл бы в ветку владельца.
    if olx_feed.handle_payment_update(token, storage.connection, update, config, owner_ids):
        return
    sender = update_chat_id(update)
    if sender and sender not in owner_ids:
        if not olx_feed.handle_public_update(token, storage.connection, update, config, owner_ids):
            logging.warning("Проигнорировано сообщение из чужого чата %s", sender)
        return
    callback = update.get("callback_query")
    if callback:
        action, _, payload = callback.get("data", "").partition(":")
        if action in {"f", "u", "a"}:
            olx_feed.handle_public_update(token, storage.connection, update, config, owner_ids)
            return
        if action in {"m", "p"}:
            chat_id = callback["message"]["chat"]["id"]
            if action == "m" and payload == "pause":
                paused = storage.setting("watcher_paused", "0") != "1"
                storage.set_setting("watcher_paused", "1" if paused else "0")
                answer = "Мониторинг на паузе" if paused else "Мониторинг возобновлён"
                keyboard = main_menu(storage)
            elif action == "m" and payload == "profiles":
                keyboard, answer = profiles_menu(storage), "Профили"
            elif action == "m" and payload == "summary":
                telegram_request(token, "sendMessage", chat_id=chat_id, text=daily_summary_text(storage), parse_mode="HTML")
                telegram_request(token, "answerCallbackQuery", callback_query_id=callback["id"], text="Сводка отправлена")
                return
            elif action == "m" and payload == "favorites":
                telegram_request(token, "sendMessage", chat_id=chat_id, text=favorite_text(storage), parse_mode="HTML")
                telegram_request(token, "answerCallbackQuery", callback_query_id=callback["id"], text="Избранное отправлено")
                return
            elif action == "m" and payload == "menu":
                keyboard, answer = main_menu(storage), "Меню"
            elif action == "p":
                key = f"profile_enabled:{payload}"
                cur_profiles = {p["id"]: p for p in effective_config(load_config(), storage).get("profiles", [])}
                cur_enabled = bool(cur_profiles.get(payload, {}).get("enabled", True))
                enabled = not cur_enabled
                storage.set_setting(key, "1" if enabled else "0")
                keyboard, answer = profiles_menu(storage), f"Профиль {'включён' if enabled else 'выключен'}"
            else:
                return
            telegram_request(token, "answerCallbackQuery", callback_query_id=callback["id"], text=answer)
            telegram_request(token, "editMessageReplyMarkup", chat_id=chat_id, message_id=callback["message"]["message_id"], reply_markup=json.dumps(keyboard, ensure_ascii=False))
            return
        if action not in {"i", "n", "d", "note"} or not payload:
            return
        ad_id, _, deal = payload.partition(":")
        if action in {"i", "n"}:
            status = "interested" if action == "i" else "ignored"
            row = storage.set_status(ad_id, status)
            answer = "Добавлено в избранное" if status == "interested" else "Больше не покажу это объявление"
            current = row["deal_status"] if row else "new"
            keyboard = deal_keyboard(ad_id, current)
            if action == "n":
                keyboard = {"inline_keyboard": []}
        elif action == "d":
            storage.set_deal_status(ad_id, deal)
            row, answer = True, f"Статус: {DEAL_LABEL.get(deal, deal)}"
            keyboard = deal_keyboard(ad_id, deal)
        else:
            chat_id = callback["message"]["chat"]["id"]
            storage.connection.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (f"pending_note:{chat_id}", ad_id)); storage.connection.commit()
            telegram_request(token, "answerCallbackQuery", callback_query_id=callback["id"], text="Пришлите следующим сообщением заметку")
            telegram_request(token, "sendMessage", chat_id=chat_id, text="📝 Напишите заметку для этого объявления следующим сообщением.")
            return
        telegram_request(token, "answerCallbackQuery", callback_query_id=callback["id"], text=answer)
        if row:
            message = callback.get("message", {})
            telegram_request(token, "editMessageReplyMarkup", chat_id=message["chat"]["id"], message_id=message["message_id"], reply_markup=json.dumps(keyboard, ensure_ascii=False))
        logging.info("Пользователь обновил %s: %s", ad_id, action)
        return
    message = update.get("message", {})
    chat_id, message_text = message.get("chat", {}).get("id"), message.get("text", "")
    pending = storage.connection.execute("SELECT value FROM meta WHERE key=?", (f"pending_note:{chat_id}",)).fetchone() if chat_id else None
    if pending and message_text and not message_text.startswith("/"):
        storage.add_note(pending["value"], message_text)
        storage.connection.execute("DELETE FROM meta WHERE key=?", (f"pending_note:{chat_id}",)); storage.connection.commit()
        telegram_request(token, "sendMessage", chat_id=chat_id, text="Заметка сохранена.")
        return
    if olx_feed.handle_admin_command(token, storage.connection, message, config):
        return
    if olx_feed.handle_public_update(token, storage.connection, update, config, owner_ids):
        return
    command = message_text.split("@", 1)[0].lower()
    if command in {"/favorites", "/избранное"}:
        telegram_request(token, "sendMessage", chat_id=message["chat"]["id"], text=favorite_text(storage), parse_mode="HTML", disable_web_page_preview=True)
    elif command in {"/start", "/menu"}:
        telegram_request(token, "sendMessage", chat_id=message["chat"]["id"], text="Панель управления помощником", reply_markup=json.dumps(main_menu(storage), ensure_ascii=False))
    elif command == "/help":
        telegram_request(token, "sendMessage", chat_id=message["chat"]["id"], text=HELP_TEXT,
                         parse_mode="HTML", reply_markup=json.dumps(main_menu(storage), ensure_ascii=False))
    elif message_text.lower().startswith("/search"):
        handle_search(token, storage, message)
    elif message_text.lower().startswith("/setprice"):
        handle_setprice(token, storage, message)
    elif message_text.lower().startswith("/remind"):
        handle_remind(token, storage, message)


def main_menu(storage: Storage) -> dict:
    paused = storage.setting("watcher_paused", "0") == "1"
    return {"inline_keyboard": [[
        {"text": "▶️ Продолжить" if paused else "⏸ Пауза", "callback_data": "m:pause"},
        {"text": "🧩 Профили", "callback_data": "m:profiles"},
    ], [
        {"text": "📊 Сводка сейчас", "callback_data": "m:summary"},
        {"text": "⭐ Избранное", "callback_data": "m:favorites"},
    ]]}


def profiles_menu(storage: Storage) -> dict:
    profiles = effective_config(load_config(), storage).get("profiles", [])
    buttons = []
    for profile in profiles:
        enabled = bool(profile.get("enabled", True))
        buttons.append([{"text": f"{'✅' if enabled else '⬜'} {profile.get('name', profile['id'])}", "callback_data": f"p:{profile['id']}"}])
    buttons.append([{"text": "⬅️ Меню", "callback_data": "m:menu"}])
    return {"inline_keyboard": buttons}


def telegram_listener(token: str, chat_id: str, stop: threading.Event, config: dict | None = None) -> None:
    storage = Storage()
    try:
        while not stop.is_set():
            try:
                offset = storage.get_offset()
                response = requests.get(
                    f"https://api.telegram.org/bot{token}/getUpdates",
                    params={"offset": offset, "timeout": 25, "allowed_updates": json.dumps(["message", "callback_query", "pre_checkout_query"])}, timeout=35,
                )
                response.raise_for_status()
                for update in response.json().get("result", []):
                    try:
                        handle_update(token, storage, update, chat_id, config)
                    except requests.RequestException as error:
                        # У callback_query есть короткий срок жизни. Старое нажатие
                        # уже нельзя подтвердить, но оно не должно зацикливать очередь.
                        storage.record_error("Telegram callback/update", Exception(safe_error(error)))
                        logging.warning("Пропущен устаревший или недоступный Telegram update: %s", safe_error(error))
                    except Exception as error:
                        storage.record_error("Telegram update", error)
                        logging.exception("Ошибка обработки Telegram update")
                    finally:
                        # Важно сохранить offset даже при ошибке одного сообщения.
                        storage.set_offset(update["update_id"] + 1)
            except requests.RequestException as error:
                storage.record_error("Telegram listener", Exception(safe_error(error)))
                logging.warning("Telegram listener: %s", safe_error(error))
                stop.wait(5)
    finally:
        storage.close()


def load_config() -> dict:
    path = ROOT / "config.yaml"
    if not path.exists():
        raise SystemExit("Скопируйте config.example.yaml в config.yaml.")
    return yaml.safe_load(path.read_text(encoding="utf-8"))


_BUDGET_CACHE: dict = {"at": 0.0, "cfg": None}


def _analytics_budget_cfg() -> dict | None:
    """Конфиг общего лимитера аналитики; None, пока контур выключен."""
    now = time.monotonic()
    if _BUDGET_CACHE["cfg"] is not None and now - _BUDGET_CACHE["at"] < 60:
        return _BUDGET_CACHE["cfg"]
    cfg = None
    try:
        raw = load_config().get("analytics") or {}
        if raw.get("enabled"):
            quota = raw.get("budget") or {}
            db_rel = raw.get("db_path") or "data/analytics.sqlite3"
            db_path = Path(db_rel)
            if not db_path.is_absolute():
                db_path = ROOT / db_path
            cfg = {
                "db_path": db_path,
                "per_minute": float(quota.get("per_minute", 20.0)),
                "burst": float(quota.get("burst", 5.0)),
            }
    except Exception:
        cfg = None
    _BUDGET_CACHE.update({"at": now, "cfg": cfg})
    return cfg


def olx_budget_acquire(service: str, kind: str) -> None:
    """Берёт токен общего лимитера перед запросом к OLX (ошибки не роняют бота)."""
    cfg = _analytics_budget_cfg()
    if cfg is None:
        return
    try:
        from analytics import budget as analytics_budget
        analytics_budget.acquire(
            service, kind, db_path=cfg["db_path"],
            rate_per_min=cfg["per_minute"], burst=cfg["burst"], max_wait=120,
        )
    except Exception as error:
        logging.debug("общий лимитер OLX недоступен: %s", error)


def olx_budget_record(service: str, kind: str, status: int | None, ok: bool = True,
                      latency_ms: int | None = None) -> None:
    """Логирует запрос в общий бюджет; 403/429 ставит паузу всему контуру."""
    cfg = _analytics_budget_cfg()
    if cfg is None:
        return
    try:
        from analytics import budget as analytics_budget
        analytics_budget.record_request(
            service, kind, status=status, latency_ms=latency_ms, ok=ok, db_path=cfg["db_path"],
        )
        if status in (403, 429):
            analytics_budget.penalize(service, kind, status=status, db_path=cfg["db_path"])
    except Exception as error:
        logging.debug("общий лимитер OLX недоступен: %s", error)


def debug_once(config: dict, count: int) -> None:
    session = olx_session()
    for search_url in config["search_urls"]:
        olx_budget_acquire("watcher", "listing")
        response = session.get(search_url, timeout=25)
        olx_budget_record("watcher", "listing", response.status_code, ok=response.status_code < 400)
        response.raise_for_status()
        for number, brief in enumerate(extract_listings(search_url, response.text, count), 1):
            listing = assess(fetch_details(session, brief), config)
            reason = evaluate(listing, config)
            verdict = "ПОДХОДИТ" if not reason else f"не подходит ({reason})"
            model = listing.model or "не определена"
            print(f"{number}. {verdict} | {listing.price_kzt} ₸ | модель: {model} | потолок: {price_limit(listing, config):,} ₸\n   {listing.title[:70]}\n   {listing.url}")


def recompute_ads(storage: Storage, config: dict) -> dict:
    """Пересчитывает причины отсева и модели уже сохранённых объявлений."""
    rows = storage.connection.execute("SELECT * FROM ads").fetchall()
    config = effective_config(config, storage)
    by_profile = {p["id"]: merge_profile(config, p) for p in config.get("profiles", [])}
    updated = remodelled = sellers_fixed = 0
    for row in rows:
        p_cfg = by_profile.get(row["profile_id"], config)
        listing = assess(Listing(
            row["ad_id"], row["url"], row["title"] or "", row["price_kzt"],
            row["description"] or "", profile_id=row["profile_id"],
        ), p_cfg)
        reason = evaluate(listing, p_cfg)
        if reason != (row["reject_reason"] or ""):
            storage.connection.execute("UPDATE ads SET reject_reason=? WHERE ad_id=?",
                                       (reason, row["ad_id"]))
            updated += 1
        # Модель обновляем отдельно от причины: раньше она переписывалась
        # только вместе с ней, и после правки одних лишь ценовых ориентиров
        # (причины те же) модель у всех записей так и оставалась пустой.
        if listing.model and listing.model != row["model"]:
            remodelled += 1
        rank = series_rank(detect_series(row["title"] or "", p_cfg.get("model_number_keywords", ()))) if p_cfg.get("gpu_series_filter", row["profile_id"] == "gpu") else None
        storage.connection.execute("UPDATE ads SET model=?, model_rank=? WHERE ad_id=?",
                                   (listing.model, rank, row["ad_id"]))
        # Имя продавца чистим от хвоста «на OLX с … Онлайн в 05:22»:
        # без этого один человек выглядел новым продавцом каждый обход.
        seller = clean_seller_name(row["seller_name"])
        if seller != row["seller_name"]:
            storage.connection.execute("UPDATE ads SET seller_name=? WHERE ad_id=?",
                                       (seller, row["ad_id"]))
            sellers_fixed += 1
        mining = int(is_mining_card(listing, p_cfg))
        if mining != (row["is_mining"] or 0):
            storage.connection.execute("UPDATE ads SET is_mining=? WHERE ad_id=?", (mining, row["ad_id"]))
    storage.connection.commit()
    mining_total = storage.connection.execute("SELECT COUNT(*) FROM ads WHERE is_mining=1").fetchone()[0]
    passed = sum(1 for r in storage.connection.execute("SELECT reject_reason FROM ads") if not r["reject_reason"])
    return {
        "total": len(rows), "updated": updated, "remodelled": remodelled,
        "sellers_fixed": sellers_fixed, "mining": mining_total, "passed": passed,
    }


def backfill_reasons(config: dict) -> None:
    """Проставляет причину отсева уже накопленным объявлениям.

    reject_reason заполняется только при добавлении нового объявления, поэтому
    без пересчёта экран отсеянных был бы пуст до следующего наплыва объявлений.
    Ничего не скачивает: считает по сохранённым заголовку и описанию.
    """
    storage = Storage()
    try:
        stats = recompute_ads(storage, config)
        print(f"Майнинговых карт помечено: {stats['mining']}.")
        unique = storage.connection.execute(
            "SELECT COUNT(DISTINCT seller_name) FROM ads WHERE seller_name IS NOT NULL").fetchone()[0]
        print(f"Имён продавцов очищено: {stats['sellers_fixed']}, уникальных продавцов: {unique}.")
        print(f"Пересчитано {stats['total']} объявлений, причин обновлено {stats['updated']}, "
              f"моделей распознано {stats['remodelled']}. Проходят фильтр: {stats['passed']}.")
        print("\nПричины отсева:")
        for r in storage.connection.execute(
                "SELECT reject_reason r, COUNT(*) c FROM ads WHERE reject_reason != '' GROUP BY r ORDER BY c DESC"):
            print(f"  {r['c']:>4}  {r['r']}")
    finally:
        storage.close()


def send_best(config: dict, dry_run: bool = True) -> None:
    """Разовая рассылка объявлений с меткой «🔥 Выгодно», ещё не ушедших в чат.

    Нужна после смены правил: объявления, просмотренные при старых фильтрах,
    в Telegram не попадали, а повторно бот их не разбирает — они уже в базе.
    По умолчанию только показывает список; отправляет с --send.
    """
    load_dotenv(ROOT / ".env")
    token, chat_id = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not dry_run and (not token or not chat_id):
        raise SystemExit("Заполните TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID в .env.")
    excellent = {m["name"]: int(m["excellent_max"]) for m in config.get("models", [])}
    storage = Storage()
    try:
        rows = storage.connection.execute(
            "SELECT * FROM ads WHERE reject_reason='' AND telegram_message_id IS NULL "
            "AND price_kzt IS NOT NULL AND model IS NOT NULL ORDER BY price_kzt").fetchall()
        best = [r for r in rows if r["price_kzt"] <= excellent.get(r["model"], 0)]
        print(f"Выгодных и не отправленных: {len(best)}")
        for row in best:
            listing = Listing(
                row["ad_id"], row["url"], row["title"] or "", row["price_kzt"],
                row["description"] or "", row["image_url"], row["search_url"],
                row["model"], row["risk_flags"] or "", row["seller_name"],
                row["seller_since"], row["profile_id"],
            )
            mark = " ⛏" if row["is_mining"] else ""
            print(f"  {row['price_kzt']:>7} ₸ | {row['model']:9}{mark} | {listing.title[:44]}")
            if dry_run:
                continue
            try:
                notify(token, chat_id, listing, storage, config)
                # Telegram ограничивает частоту в один чат; пауза бережёт от 429.
                time.sleep(2)
            except requests.RequestException as error:
                storage.record_error("Разовая рассылка", error, listing)
                logging.warning("Не отправлено %s: %s", listing.ad_id, safe_error(error))
        print("\nЭто предпросмотр. Для отправки добавьте --send." if dry_run
              else f"\nОтправлено: {len(best)}.")
    finally:
        storage.close()


def print_favorites() -> None:
    storage = Storage()
    try:
        print(BeautifulSoup(favorite_text(storage), "html.parser").get_text("\n"))
    finally:
        storage.close()


def wait_next_cycle(storage: Storage, stop: threading.Event, started: float) -> None:
    """Ждёт до следующего цикла, реагируя на смену частоты и ручной запуск из панели."""
    while not stop.is_set():
        if storage.setting("personal_run_now", "0") == "1" and storage.setting("watcher_paused", "0") != "1":
            storage.set_setting("personal_run_now", "0")
            return
        interval = max(60, int(effective_config(load_config(), storage).get("poll_interval_seconds", 3600)))
        if time.monotonic() - started >= interval:
            return
        stop.wait(5)


def main(debug_count: int | None = None) -> None:
    config = load_config()
    if debug_count is not None:
        debug_once(config, debug_count); return
    load_dotenv(ROOT / ".env")
    token, chat_id = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id or "replace_me" in f"{token}{chat_id}":
        raise SystemExit("Заполните TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID в .env.")
    storage = Storage()
    session = olx_session()
    stop = threading.Event()
    threading.Thread(target=telegram_listener, args=(token, chat_id, stop, config), daemon=True, name="telegram-listener").start()
    threading.Thread(target=daily_summary_loop, args=(token, chat_id, config, stop), daemon=True, name="daily-summary").start()
    import olx_feed
    owner_ids = {cid.strip() for cid in chat_id.split(",")}
    public = bool(olx_feed.settings(config)["enabled"])
    if public:
        # Отдельный поток: публичные выдачи опрашиваются раз в пару минут,
        # а полный обход видеокарт занимает куда дольше и шёл бы помехой.
        threading.Thread(target=olx_feed.feed_loop, args=(token, config, owner_ids, stop),
                         daemon=True, name="public-feed").start()
        logging.info("Публичный режим включён")
    register_commands(token, owner_ids, public)
    olx_feed.setup_menu_button(token, config)
    start_cfg = effective_config(config, storage)
    logging.info("Помощник запущен: обход раз в %s сек.; команды Telegram по «/»", start_cfg.get("poll_interval_seconds", 3600))
    try:
        while not stop.is_set():
            started = time.monotonic(); scanned = new = matched = 0
            if storage.setting("watcher_paused", "0") == "1":
                logging.info("Мониторинг на паузе — управление доступно в Telegram и панели")
                stop.wait(5)
                continue
            if storage.setting("personal_run_now", "0") == "1":
                storage.set_setting("personal_run_now", "0")
            cycle_config = effective_config(load_config(), storage)
            max_pages = max(0, int(cycle_config.get("max_pages_per_search", 0)))
            page_delay = max(0.5, float(cycle_config.get("page_delay_seconds", 1.5)))
            max_candidates = max(1, int(cycle_config.get("max_candidates_per_search", 60)))
            missing_limit = max(1, int(cycle_config.get("missing_cycles_before_gone", 3)))
            notify_existing = bool(cycle_config.get("notify_existing_on_first_run", False))
            profiles = [p for p in cycle_config.get("profiles", []) if p.get("enabled", True)]
            seen_ids: set[str] = set()
            complete_urls: list[str] = []
            for profile in profiles:
                profile_config = merge_profile(cycle_config, profile)
                for search_url in profile_config.get("search_urls", []):
                    # Базовый снимок отдельно на каждую ссылку: добавить новый
                    # город иначе значило бы разослать всю его выдачу как
                    # новинки. Ссылка, по которой в базе уже есть объявления,
                    # считается пройденной — она работала до этой правки.
                    url_key = f"baseline_done:{search_url}"
                    url_baseline = not storage.setting(url_key) and not storage.url_has_history(search_url)
                    page_number, cycle_ids, url_complete = 1, set(), True
                    while max_pages == 0 or page_number <= max_pages:
                        try:
                            _started = time.monotonic()
                            olx_budget_acquire("watcher", "listing")
                            response = session.get(page_url(search_url, page_number), timeout=25)
                            olx_budget_record("watcher", "listing", response.status_code,
                                              ok=response.status_code < 400,
                                              latency_ms=int((time.monotonic() - _started) * 1000))
                            response.raise_for_status()
                            cards = extract_listings(search_url, response.text, max_candidates)
                        except NETWORK_ERRORS as error:
                            storage.record_error("Страница выдачи OLX", error)
                            logging.warning("Не удалось прочитать страницу %d: %s", page_number, error)
                            # 502 после последней страницы — обычный конец рубрики,
                            # а не сбой: список к этому моменту уже полон.
                            url_complete = page_number > 1
                            break
                        if not cards or all(card.ad_id in cycle_ids for card in cards):
                            break
                        page_new = 0
                        for brief in cards:
                            if brief.ad_id in cycle_ids:
                                continue
                            cycle_ids.add(brief.ad_id); scanned += 1
                            if storage.has(brief.ad_id):
                                decrease = storage.observe_price(brief)
                                if decrease:
                                    notify_price_drop(token, chat_id, brief, *decrease)
                                    logging.info("Снижение цены: %s (%s → %s)", brief.ad_id, *decrease)
                                continue
                            new += 1; page_new += 1
                            if url_baseline and not notify_existing:
                                storage.add_baseline(replace(brief, profile_id=profile_config["id"])); continue
                            try:
                                listing = assess(fetch_details(session, replace(brief, profile_id=profile_config["id"])), profile_config)
                                reason = evaluate(listing, profile_config)
                                rank = (series_rank(detect_series(listing.title or "",
                                        profile_config.get("model_number_keywords", ())))
                                        if profile_config.get("gpu_series_filter", profile_config["id"] == "gpu") else None)
                                storage.add_new(listing, reason, is_mining_card(listing, profile_config), rank)
                                if not reason:
                                    notify(token, chat_id, listing, storage, profile_config); matched += 1
                            except NETWORK_ERRORS as error:
                                storage.record_error("Карточка объявления OLX", error, brief)
                                storage.add_baseline(brief)
                                logging.warning("Пропущено объявление %s: %s", brief.ad_id, error)
                            except Exception as error:
                                storage.record_error("Обработка объявления", error, brief)
                                logging.exception("Ошибка при обработке %s", brief.ad_id)
                        logging.info("%s · страница %d: карточек %d; новых %d", profile_config.get("name", profile_config["id"]), page_number, len(cards), page_new)
                        page_number += 1; stop.wait(page_delay)
                    seen_ids |= cycle_ids
                    if url_complete and cycle_ids:
                        complete_urls.append(search_url)
                        if url_baseline:
                            storage.set_setting(url_key, "1")
                            logging.info("Базовый снимок построен: %s (%d объявлений)", search_url, len(cycle_ids))
            gone = storage.sweep_missing(complete_urls, seen_ids, missing_limit)
            if gone:
                logging.info("Помечено снятыми: %d", gone)
            duration = round(time.monotonic() - started, 1)
            storage.set_setting("personal_last_cycle", json.dumps({
                "at": int(time.time()), "scanned": scanned, "new": new,
                "matched": matched, "gone": gone, "duration": duration,
            }))
            logging.info("ИТОГ ПРОГОНА: просмотрено=%d, новых=%d, отправлено=%d, снято=%d, время=%.1f сек.",
                         scanned, new, matched, gone, duration)
            wait_next_cycle(storage, stop, started)
    finally:
        stop.set(); storage.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="OLX-помощник с Telegram-избранным")
    parser.add_argument("--debug", type=int, metavar="N", help="один раз проверить N карточек без сохранения")
    parser.add_argument("--favorites", action="store_true", help="вывести избранное в терминал, от дешёвых к дорогим")
    parser.add_argument("--backfill-reasons", action="store_true", help="пересчитать причины отсева для уже сохранённых объявлений")
    parser.add_argument("--send-best", action="store_true", help="показать выгодные объявления, ещё не ушедшие в Telegram")
    parser.add_argument("--send", action="store_true", help="вместе с --send-best: действительно отправить")
    args = parser.parse_args()
    ROOT.joinpath("data").mkdir(exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    console = logging.StreamHandler(); console.setFormatter(formatter)
    error_file = logging.FileHandler(ROOT / "data" / "errors.log", encoding="utf-8")
    error_file.setLevel(logging.WARNING); error_file.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=[console, error_file])
    try:
        if args.favorites:
            print_favorites()
        elif args.backfill_reasons:
            backfill_reasons(load_config())
        elif args.send_best:
            send_best(load_config(), dry_run=not args.send)
        else:
            main(args.debug)
    except KeyboardInterrupt:
        sys.exit(0)
