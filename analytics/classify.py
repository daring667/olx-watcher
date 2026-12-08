"""Классификация объявлений: группа товара, решение и уверенность.

Правила v1 — детерминированные и объяснимые. Задача не «угадать всё», а
отделить товар для аналитики от мусора и честно показать, где правило
не уверено: такие объявления уходят в очередь админа.

В каждом решении хранится версия правил, классификатора и порогов, чтобы
после калибровки можно было переиграть историю и понять, что изменилось.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

CLASSIFIER_VERSION = "rules-v1"
RULES_VERSION = "2026-12-08.3"
THRESHOLD_VERSION = "start-1"

DEFAULT_ACCEPT = 0.75
DEFAULT_REJECT = 0.45

GROUP_NAMES = {
    "gpu": "Видеокарта",
    "cpu": "Процессор",
    "mb": "Материнская плата",
    "ram": "Память",
    "storage": "Накопитель",
    "ssd": "Накопитель",
    "hdd": "Накопитель",
    "psu": "Блок питания",
    "case": "Корпус",
    "cooling": "Охлаждение",
    "monitor": "Монитор",
}

PRIMARY_GROUPS = {"gpu", "cpu", "mb", "ram", "storage", "ssd", "hdd", "psu", "monitor"}

SUBCATEGORY_GROUPS = {
    "videokarty": "gpu",
    "protsessory": "cpu",
    "materinskie-platy": "mb",
    "moduli-pamyati": "ram",
    "zhestkie-diski": "storage",
    "bloki-pitaniya": "psu",
    "korpusa": "case",
    "monitory": "monitor",
}

INTENT_PATTERNS = (
    ("wanted", re.compile(
        r"(?<!не )\b(куплю|ищу|приму в дар|покупаю|разыскиваю|нужен|нужна|нужно)\b")),
    ("service", re.compile(
        r"\b(ремонт|услуг[аиу]|настройк[аиу]|чистк[аиу]|профилактик[аиу]|"
        r"восстановлени[ея]|перепайк[аиу]|прошивк[аиу])\b")),
    ("parts", re.compile(
        r"\b(на запчасти|запчасти|донор|нерабоч\w*|не работает|неисправ\w*|"
        r"сгорел\w*|битая|треснул\w*|трещин\w*|не включается|артефакт\w*)\b")),
    ("exchange", re.compile(r"\b(обмен|обменяю|бартер)\b")),
)

LOT = re.compile(r"\b(оптом|опт|лот|лотом|пачкой|за все|все вместе)\b")
BUNDLE = re.compile(r"\b(с процессором|плюс процессор|в комплекте с|вместе с|мать\s*\+\s*проц|проц\s*\+\s*мать)\b")

COMPONENT_NOUN = re.compile(
    r"\b(видеокарт\w*|видюх\w*|процессор\w*|материнск\w*|материнк\w*|"
    r"озу|оперативн\w* памят\w*|ssd|hdd|nvme|накопител\w*|блок\w* питани\w*|"
    r"корпус\w*|кулер\w*|вентилятор\w*|охлаждени\w*|монитор\w*|"
    r"материнская плата|жестк\w*\s+диск\w*)\b"
)

VENDOR_GPU = re.compile(
    r"\b(asus|msi|gigabyte|aorus|palit|zotac|sapphire|powercolor|"
    r"evga|inno3d|pny|colorful|galax|kfa2|manli|his|xfx|leadtek|"
    r"gainward|asus rog|tuf|strix|nvidia|geforce|radeon)\b"
)

GPU_MODEL = re.compile(
    r"\b(rtx|gtx|rx|radeon|gt)\s?([1-9]\d{2,3})\s?(ti\s?super|super|ti|xtx|xt|gre|m)?\b"
)
GPU_ARC = re.compile(r"\barc\s?([ab]\d{3})\b")
GPU_VEGA = re.compile(r"\bvega\s?(\d{2,3})\b")
GPU_RADEON_R = re.compile(r"\b(r[579])\s?(\d{3})\s?(x)?\b")
GPU_IMPLICIT = re.compile(
    r"\b(5090|5080|5070|5060|4090|4080|4070|4060|3090|3080|3070|3060|3050|"
    r"2080|2070|2060|1660|1650|1080|1070|1060|1050|6900|6800|6700|6600|7900|7800|7700|7600|5700|5600)"
    r"\s?(ti\s?super|super|ti|xtx|xt|gre)?\b"
)
GPU_NOUN = re.compile(r"\b(видеокарт\w*|видюх\w*|графическ\w* карт\w*|gpu)\b")
GPU_ACCESSORY = re.compile(
    r"^(держател\w*|подставк\w*|кронштейн\w*|райзер\w*|переходник\w*|удлинител\w*|кабел\w*|шлейф\w*)\b"
    r"|\b(держател\w*|подставк\w*|кронштейн\w*|райзер\w*)\s+для\s+(видеокарт|видюх|gpu)"
)
MEMORY_GB = re.compile(r"\b(\d{1,2})\s?(?:gb|гб|g)\b")

INTEL_CPU = re.compile(r"\bi\s?([3579])\s?(\d{4,5})\s?(kf|ks|xe|k|f|t|g|x)?\b")
RYZEN_CPU = re.compile(r"\bryzen\s?(?:([3579])\s?)?([1-9]\d{3})\s?(x3d|xt|ge|gt|x|g|f|af|t)?\b")
XEON_OLD = re.compile(r"\bxeon\s?(e[357])\s?(\d{4})\s?(v\d)?\b")
XEON_NEW = re.compile(r"\bxeon\s?(silver|gold|platinum)\s?(\d{4})\b")
CPU_NOUN = re.compile(r"\b(процессор\w*|cpu)\b")
SOCKET = re.compile(r"\b(lga\s?(1150|1151|1200|1700|1851|2066)|am4|am5|tr4|strx4)\b")

MB_NOUN = re.compile(r"\b(материнск\w* плат\w*|материнк\w*|мать|motherboard|mobo)\b")
CHIPSET = re.compile(r"\b([abhxz]\d{3})(?:[a-z]{1,2})?\b")

RAM_NOUN = re.compile(r"\b(оперативн\w* памят\w*|озу|ram)\b")
DDR = re.compile(r"\bddr\s?([2345])\b")
FREQ = re.compile(r"\b(\d{3,4})\s?(mhz|мгц)\b")
KIT = re.compile(r"\b([2-4])\s?x\s?(\d{1,2})\b")

STORAGE_NOUN = re.compile(r"\b(ssd|hdd|nvme|накопител\w*|m\.2|жестк\w*\s+диск\w*)\b")
SSD = re.compile(r"\b(ssd|nvme|m\.2)\b")
HDD = re.compile(r"\b(hdd|жестк\w*\s+диск\w*)\b")
CAPACITY = re.compile(r"\b(\d+(?:\.\d+)?)\s?(tb|тб|gb|гб)\b")

PSU_NOUN = re.compile(r"\b(блок\w* питани\w*|бп|psu)\b")
WATT = re.compile(r"\b(\d{3,4})\s?(w|вт|ватт\w*)\b")
CERT = re.compile(r"\b(80\s?plus|бронз\w*|bronze|голд|gold|platinum|платин\w*|titanium)\b")

CASE_NOUN = re.compile(r"\b(корпус\w*)\b")
CASE_FORM = re.compile(r"\b(e\s?atx|atx|m\s?atx|matx|mini\s?itx|itx)\b")
CASE_CONTEXT = re.compile(r"\b(для пк|для компьютера|системн\w* блока|системник|пк)\b")

COOL_NOUN = re.compile(r"\b(кулер\w*|вентилятор\w*|охлаждени\w*|сжо|водянк\w*|радиатор\w*|aio)\b")
COOL_LIQUID = re.compile(r"\b(сжо|водянк\w*|водяное|жидкостн\w*|aio)\b")
TERMO = re.compile(r"\b(термопаст\w*|термопрокладк\w*|жидк\w* металл)\b")

MONITOR_NOUN = re.compile(r"\b(монитор\w*)\b")
INCH = re.compile(r"\b(\d{2}(?:[.,]\d)?)\s?(дюйм\w*|inch|in)\b")
INCH_SHORT = re.compile(r"\bмонитор\w*\s?(\d{2})\b")
RESOLUTION = (
    (re.compile(r"\b(8k|uhd\s?8k|7680)\b"), "4320p"),
    (re.compile(r"\b(4k|uhd|2160p?)\b"), "2160p"),
    (re.compile(r"\b(2k|qhd|wqhd|1440p?)\b"), "1440p"),
    (re.compile(r"\b(full\s?hd|fhd|1080p?)\b"), "1080p"),
    (re.compile(r"\b(hd|720p?)\b"), "720p"),
)
HZ = re.compile(r"\b(\d{2,3})\s?(hz|гц)\b")


@dataclass
class Match:
    group_key: str
    group_name: str
    confidence: float
    attributes: dict = field(default_factory=dict)
    evidence: list[str] = field(default_factory=list)

    @property
    def prefix(self) -> str:
        return self.group_key.split("/", 1)[0]

    @property
    def category_prefix(self) -> str:
        p = self.prefix
        return "storage" if p in ("ssd", "hdd") else p


@dataclass
class Classification:
    group_key: str | None
    group_name: str | None
    decision: str                 # accepted | rejected | disputed
    reason: str
    confidence: float
    intent: str = "sell"
    attributes: dict = field(default_factory=dict)
    evidence: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    classifier_version: str = CLASSIFIER_VERSION
    rules_version: str = RULES_VERSION
    threshold_version: str = THRESHOLD_VERSION

    def as_json(self) -> str:
        return json.dumps({
            "group_key": self.group_key, "group_name": self.group_name,
            "decision": self.decision, "reason": self.reason,
            "confidence": self.confidence, "intent": self.intent,
            "attributes": self.attributes, "evidence": self.evidence,
            "conflicts": self.conflicts,
            "classifier_version": self.classifier_version,
            "rules_version": self.rules_version,
            "threshold_version": self.threshold_version,
        }, ensure_ascii=False)


def normalize(text: str | None) -> str:
    value = re.sub(r"<[^>]+>", " ", text or "")
    value = value.lower().replace("ё", "е")
    value = value.replace('"', " inch ").replace("''", " inch ")
    value = re.sub(r"[^0-9a-zа-я./]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def _memory(values: list[str]) -> int | None:
    distinct = {int(value) for value in values if value.isdigit() and 1 <= int(value) <= 64}
    return distinct.pop() if len(distinct) == 1 else None


def _extract_gpu_models(text: str, *, allow_implicit: bool) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for brand, number, suffix in GPU_MODEL.findall(text):
        prefix = "rx" if brand == "radeon" else brand
        found.append((f"{prefix}{number}", suffix or ""))
    for model_code in GPU_ARC.findall(text):
        found.append((f"arc-{model_code}", ""))
    for vega_number in GPU_VEGA.findall(text):
        found.append((f"rx-vega{vega_number}", ""))
    for r_series, number, suffix in GPU_RADEON_R.findall(text):
        found.append((f"{r_series}-{number}", suffix or ""))
    # Обратный порядок: «7600 GT» — старая NVIDIA, а не RX 7600.
    for number, _suffix in re.findall(r"\b(\d{3,4})\s?(gt|gts)\b", text):
        found.append((f"gt{number}", ""))
    if not found and allow_implicit:
        for match in GPU_IMPLICIT.finditer(text):
            number, suffix = match.group(1), match.group(2) or ""
            before = text[max(0, match.start() - 24):match.start()]
            value = int(number)
            if re.search(r"\b(gtx|geforce)\b", before):
                brand = "gtx"
            elif re.search(r"\b(gt|nvidia)\b", before):
                brand = "gt"
            elif "radeon" in before or value >= 5600:
                brand = "rx"
            elif value < 2000:
                brand = "gtx"
            else:
                brand = "rtx"
            found.append((f"{brand}{number}", suffix))
    return found


def detect_gpu(text: str, *, subcategory: str | None = None) -> Match | None:
    if GPU_ACCESSORY.search(text):
        return Match("gpu/accessory", GROUP_NAMES["gpu"], 0.35,
                     evidence=["аксессуар для видеокарты"])
    noun = GPU_NOUN.search(text)
    vendor_match = VENDOR_GPU.search(text)
    allow_implicit = bool(noun or vendor_match or subcategory == "videokarty")
    models = _extract_gpu_models(text, allow_implicit=allow_implicit)
    if not models and not noun:
        return None
    # «Кулер для видеокарты RTX 3060» — аксессуар, а не карта.
    if (text.startswith(("кулер ", "вентилятор ", "радиатор "))
            or re.search(r"\b(кулер|вентилятор|радиатор|охлаждени\w*)\w*\s+для\s+(видеокарт|видюх|gpu)", text)):
        return None
    if not models:
        return Match("gpu/other", GROUP_NAMES["gpu"], 0.5,
                     evidence=["видеокарта без модели"])

    distinct = {base for base, _ in models}
    if len(distinct) > 1:
        return Match("gpu/multiple", GROUP_NAMES["gpu"], 0.5,
                     evidence=[f"модели: {', '.join(sorted(distinct))}"])

    base, suffix = models[0]
    model = base + (f"-{suffix.replace(' ', '')}" if suffix else "")
    memory = _memory(MEMORY_GB.findall(text))
    key = f"gpu/{model}" + (f"/{memory}gb" if memory else "")

    confidence = 0.72
    evidence = [f"модель {model.upper()}"]
    if noun:
        confidence += 0.1
        evidence.append("слово «видеокарта»")
    if vendor_match:
        confidence += 0.04
        evidence.append("вендор")
    if memory:
        confidence += 0.05
        evidence.append(f"{memory} ГБ")
    if re.search(r"\b(ноутбук\w*|laptop|ноут)\b", text):
        return Match("gpu/laptop", GROUP_NAMES["gpu"], 0.55,
                     evidence=["видеокарта для ноутбука"])
    if re.search(r"\b(кулер\w*|вентилятор\w*|радиатор\w*)\b", text) and not noun:
        confidence -= 0.2
    attributes = {"model": model, "vendor": vendor_match.group(0) if vendor_match else None}
    if memory:
        attributes["memory_gb"] = memory
    return Match(key, GROUP_NAMES["gpu"], min(confidence, 0.98), attributes, evidence)


def detect_cpu(text: str) -> Match | None:
    noun = CPU_NOUN.search(text)
    intel = INTEL_CPU.search(text)
    ryzen = RYZEN_CPU.search(text)
    xeon_old = XEON_OLD.search(text)
    xeon_new = XEON_NEW.search(text)
    if not any((intel, ryzen, xeon_old, xeon_new)) and not noun:
        return None

    if intel:
        family, number, suffix = intel.groups()
        model = f"intel-i{family}-{number}{suffix or ''}"
    elif ryzen:
        family, number, suffix = ryzen.groups()
        prefix = f"ryzen{family}" if family else "ryzen"
        model = f"{prefix}-{number}{suffix or ''}"
    elif xeon_old:
        family, number, version = xeon_old.groups()
        model = f"xeon-{family}-{number}{version or ''}"
    elif xeon_new:
        family, number = xeon_new.groups()
        model = f"xeon-{family}-{number}"
    else:
        return Match("cpu/other", GROUP_NAMES["cpu"], 0.5, evidence=["процессор без модели"])

    socket = SOCKET.search(text)
    confidence = 0.78
    evidence = [f"модель {model}"]
    if noun:
        confidence += 0.1
        evidence.append("слово «процессор»")
    if socket:
        confidence += 0.05
        evidence.append(socket.group(0))
    if re.search(r"\b(ноутбук\w*|laptop|ноут)\b", text) and not noun:
        confidence -= 0.2
    attributes = {"model": model}
    if socket:
        attributes["socket"] = socket.group(0).replace(" ", "")
    return Match(f"cpu/{model}", GROUP_NAMES["cpu"], min(confidence, 0.98), attributes, evidence)


def detect_motherboard(text: str) -> Match | None:
    noun = MB_NOUN.search(text)
    socket = SOCKET.search(text)
    chipset = CHIPSET.search(text)
    if not noun and not (socket and chipset):
        return None
    if noun and re.search(r"\b(процессор\w*|cpu|памят\w*|озу)\b", text) and not socket and not chipset:
        return Match("mb/other", GROUP_NAMES["mb"], 0.5, evidence=["плата без сокета/чипсета"])

    parts = []
    if socket:
        parts.append(socket.group(0).replace(" ", ""))
    if chipset:
        parts.append(chipset.group(1))
    key = "mb/" + ("/".join(parts) if parts else "other")
    confidence = 0.7
    evidence = []
    if noun:
        confidence += 0.1
        evidence.append("слово «материнская плата»")
    if socket:
        confidence += 0.06
        evidence.append(socket.group(0))
    if chipset:
        confidence += 0.06
        evidence.append(chipset.group(1))
    attributes = {}
    if socket:
        attributes["socket"] = socket.group(0).replace(" ", "")
    if chipset:
        attributes["chipset"] = chipset.group(1)
    return Match(key, GROUP_NAMES["mb"], min(confidence, 0.98), attributes, evidence)


def detect_ram(text: str) -> Match | None:
    noun = RAM_NOUN.search(text)
    ddr = DDR.search(text)
    if not noun and not ddr:
        return None
    frequency = FREQ.search(text)
    kit = KIT.search(text)
    if kit:
        total = int(kit.group(1)) * int(kit.group(2))
    else:
        sizes = [int(value) for value in re.findall(r"\b(\d{1,3})\s?(?:gb|гб)\b", text)]
        total = max(sizes) if sizes else None
    if not ddr and not total:
        return Match("ram/other", GROUP_NAMES["ram"], 0.5, evidence=["память без типа"])

    gen = ddr.group(1) if ddr else "?"
    key = f"ram/ddr{gen}" + (f"/{total}gb" if total else "")
    confidence = 0.72
    evidence = []
    if noun:
        confidence += 0.08
        evidence.append("слово «память»")
    if ddr:
        confidence += 0.07
        evidence.append(f"DDR{gen}")
    if total:
        confidence += 0.04
        evidence.append(f"{total} ГБ")
    if frequency:
        confidence += 0.02
        evidence.append(frequency.group(0))
    attributes = {"ddr": gen}
    if total:
        attributes["total_gb"] = total
    if kit:
        attributes["kit"] = f"{kit.group(1)}x{kit.group(2)}"
    if frequency:
        attributes["mhz"] = int(frequency.group(1))
    return Match(key, GROUP_NAMES["ram"], min(confidence, 0.98), attributes, evidence)


def detect_storage(text: str) -> Match | None:
    noun = STORAGE_NOUN.search(text)
    ssd = SSD.search(text)
    hdd = HDD.search(text)
    if not noun and not (ssd or hdd):
        return None
    kind = "ssd" if ssd else ("hdd" if hdd else "storage")
    capacity = CAPACITY.search(text)
    key = f"{kind}/" + (capacity.group(0).replace(" ", "") if capacity else "other")
    confidence = 0.72
    evidence = []
    if noun:
        confidence += 0.08
        evidence.append("слово «накопитель/диск»")
    if ssd or hdd:
        confidence += 0.06
        evidence.append("SSD" if ssd else "HDD")
    if capacity:
        confidence += 0.06
        evidence.append(capacity.group(0))
    if re.search(r"\b(внешн\w*|portable)\b", text):
        confidence -= 0.15
        evidence.append("внешний")
    attributes = {"kind": kind}
    if capacity:
        attributes["capacity"] = capacity.group(0).replace(" ", "")
    return Match(key, GROUP_NAMES["storage"], min(confidence, 0.98), attributes, evidence)


def detect_psu(text: str) -> Match | None:
    noun = PSU_NOUN.search(text)
    watt = WATT.search(text)
    if not noun and not watt:
        return None
    if re.search(r"\b(адаптер\w*|зарядк\w*|для ноутбук\w*)\b", text):
        return Match("psu/adapter", GROUP_NAMES["psu"], 0.4, evidence=["адаптер, не БП ПК"])
    key = f"psu/{watt.group(1)}w" if watt else "psu/other"
    confidence = 0.7
    evidence = []
    if noun:
        confidence += 0.1
        evidence.append("слово «блок питания»")
    if watt:
        confidence += 0.07
        evidence.append(watt.group(0))
    cert = CERT.search(text)
    if cert:
        confidence += 0.03
        evidence.append(cert.group(0))
    attributes = {}
    if watt:
        attributes["watt"] = int(watt.group(1))
    if cert:
        attributes["cert"] = cert.group(0)
    return Match(key, GROUP_NAMES["psu"], min(confidence, 0.98), attributes, evidence)


def detect_case(text: str) -> Match | None:
    noun = CASE_NOUN.search(text)
    if not noun:
        return None
    form = CASE_FORM.search(text)
    context = CASE_CONTEXT.search(text)
    if not form and not context:
        return None
    if re.search(r"\b(вентилятор\w*|кулер\w*)\b", text) and not form and not context:
        return None
    key = "case/" + (form.group(1).replace(" ", "") if form else "other")
    confidence = 0.72
    evidence = ["слово «корпус»"]
    if form:
        confidence += 0.08
        evidence.append(form.group(1))
    if context:
        confidence += 0.05
        evidence.append("контекст ПК")
    attributes = {}
    if form:
        attributes["form"] = form.group(1).replace(" ", "")
    return Match(key, GROUP_NAMES["case"], min(confidence, 0.98), attributes, evidence)


def detect_cooling(text: str) -> Match | None:
    if TERMO.search(text):
        return Match("cooling/consumable", GROUP_NAMES["cooling"], 0.35,
                     evidence=["термопаста/прокладка — расходник"])
    noun = COOL_NOUN.search(text)
    if not noun:
        return None
    liquid = COOL_LIQUID.search(text)
    key = "cooling/liquid" if liquid else "cooling/air"
    confidence = 0.68
    evidence = [noun.group(0)]
    if liquid:
        confidence += 0.12
        evidence.append("жидкостное")
    socket = SOCKET.search(text)
    if socket:
        confidence += 0.05
        evidence.append(socket.group(0))
    attributes = {"kind": "liquid" if liquid else "air"}
    if socket:
        attributes["socket"] = socket.group(0).replace(" ", "")
    return Match(key, GROUP_NAMES["cooling"], min(confidence, 0.98), attributes, evidence)


def detect_monitor(text: str) -> Match | None:
    noun = MONITOR_NOUN.search(text)
    if not noun:
        return None
    inch = INCH.search(text) or INCH_SHORT.search(text)
    resolution = next((code for pattern, code in RESOLUTION if pattern.search(text)), None)
    hz = HZ.search(text)
    parts = []
    if inch:
        parts.append(inch.group(1).replace(",", "."))
    if resolution:
        parts.append(resolution)
    key = "monitor/" + ("/".join(parts) if parts else "other")
    confidence = 0.74
    evidence = ["слово «монитор»"]
    if inch:
        confidence += 0.07
        evidence.append(f"{inch.group(1)}″")
    if resolution:
        confidence += 0.06
        evidence.append(resolution)
    if hz:
        confidence += 0.03
        evidence.append(hz.group(0))
    attributes = {}
    if inch:
        attributes["inch"] = inch.group(1).replace(",", ".")
    if resolution:
        attributes["resolution"] = resolution
    if hz:
        attributes["hz"] = int(hz.group(1))
    return Match(key, GROUP_NAMES["monitor"], min(confidence, 0.98), attributes, evidence)


def detect(text: str, *, subcategory: str | None = None) -> list[Match]:
    matches = []
    detectors = (
        lambda t: detect_gpu(t, subcategory=subcategory),
        detect_cpu,
        detect_motherboard,
        detect_ram,
        detect_storage,
        detect_psu,
        detect_monitor,
        detect_case,
        detect_cooling,
    )
    for detector in detectors:
        found = detector(text)
        if found:
            matches.append(found)
    matches.sort(key=lambda item: item.confidence, reverse=True)
    return matches


def _intent(text: str) -> str:
    for name, pattern in INTENT_PATTERNS:
        if pattern.search(text):
            return name
    return "sell"


def _conflicts(matches: list[Match], primary: Match | None, text: str) -> list[str]:
    if not primary:
        return []
    result = []
    for match in matches:
        if match is primary:
            continue
        if match.prefix not in PRIMARY_GROUPS or match.category_prefix == primary.category_prefix:
            continue
        if match.confidence >= 0.8 or (BUNDLE.search(text) and match.confidence >= 0.5):
            result.append(match.group_name)
    return result


def classify(
    title: str | None,
    description: str | None = None,
    subcategory: str | None = None,
    *,
    accept: float = DEFAULT_ACCEPT,
    reject: float = DEFAULT_REJECT,
    threshold_version: str = THRESHOLD_VERSION,
) -> Classification:
    """Возвращает решение по объявлению. Без сети и без базы — чистая функция."""
    title_norm = normalize(title)
    full_norm = normalize(f"{title or ''} {description or ''}")
    intent = _intent(full_norm)

    title_matches = detect(title_norm, subcategory=subcategory)
    full_matches = detect(full_norm, subcategory=subcategory)

    # Приоритет заголовка: если сам заголовок однозначно задаёт группу (особенно
    # при совпадении с подкатегорией), спецификации в описании («БП 450 Вт»,
    # «раскрывает монитор 144 Гц», «DDR5») не должны превращать товар в лот.
    title_primary = [m for m in title_matches if m.prefix in PRIMARY_GROUPS]
    expected_sub = SUBCATEGORY_GROUPS.get(subcategory or "")
    single_title = len(title_primary) == 1 and title_primary[0].confidence >= 0.72
    if not single_title and expected_sub and len(title_primary) == 1:
        single_title = title_primary[0].category_prefix == expected_sub

    if single_title:
        anchor = title_primary[0]
        # Пробуем уточнить атрибуты/модель по полному тексту той же категории,
        # но если в описании перечислено несколько моделей этой же группы —
        # доверяем одиночному заголовку, если заголовок уже содержит конкретную модель.
        same_cat = [m for m in full_matches if m.category_prefix == anchor.category_prefix]
        if same_cat and not (
            not anchor.group_key.endswith("/other") and same_cat[0].group_key.endswith("/multiple")
        ):
            best = same_cat[0] if same_cat[0].confidence >= anchor.confidence else anchor
        else:
            best = anchor
        conflicts = _conflicts(title_matches, best, title_norm)
    else:
        matches = full_matches
        best = matches[0] if matches else None
        conflicts = _conflicts(matches, best, full_norm)

    if best and expected_sub:
        if best.category_prefix == expected_sub:
            best.confidence = min(0.98, best.confidence + 0.05)
            best.evidence.append("подкатегория OLX совпала")
        elif best.confidence < 0.85:
            best.confidence = max(0.0, best.confidence - 0.05)

    def result(decision: str, reason: str, confidence: float,
               match: Match | None = None) -> Classification:
        return Classification(
            group_key=match.group_key if match else None,
            group_name=match.group_name if match else None,
            decision=decision,
            reason=reason,
            confidence=round(confidence, 2),
            intent=intent,
            attributes=match.attributes if match else {},
            evidence=match.evidence if match else [],
            conflicts=conflicts,
            threshold_version=threshold_version,
        )

    if intent == "wanted":
        return result("rejected", "wanted", 0.95, None)
    if intent == "service":
        return result("rejected", "service", 0.92, None)
    if intent == "parts":
        return result("rejected", "parts", 0.88, None)

    if best is None:
        if COMPONENT_NOUN.search(full_norm):
            return result("disputed", "unknown_group", 0.4, None)
        return result("rejected", "not_component", 0.2, None)

    if conflicts:
        primary = next((m for m in (title_matches if single_title else full_matches) if m.prefix in PRIMARY_GROUPS), best)
        return result("disputed", "multiple_items", primary.confidence, primary)
    if LOT.search(full_norm):
        return result("disputed", "lot", best.confidence, best)

    if best.confidence >= accept:
        return result("accepted", "ok", best.confidence, best)
    if best.confidence >= reject:
        return result("disputed", "borderline", best.confidence, best)
    return result("rejected", "low_confidence", best.confidence, best)
