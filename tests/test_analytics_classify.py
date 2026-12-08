"""Тесты классификатора OLX."""
from analytics.classify import classify


def test_gpu_accepted():
    c = classify("Видеокарта Gigabyte Radeon RX 9070 XT AORUS ELITE 16G", None, "videokarty")
    assert c.decision == "accepted"
    assert c.group_key.startswith("gpu/rx9070-xt")
    assert c.confidence >= 0.8


def test_gpu_with_memory():
    c = classify("ASUS RTX 5060 Prime 8GB OC Edition PRIME-RTX5060-O8G 8 Гб", None, "videokarty")
    assert c.decision == "accepted"
    assert c.attributes.get("memory_gb") == 8


def test_gpu_prefix_cooler_not_gpu():
    c = classify("Кулер для видеокарты RTX 3060", None, None)
    assert c.decision == "disputed"


def test_gpu_laptop_disputed():
    c = classify("Видеокарта для ноутбука RTX 3060 6GB", None, None)
    assert c.decision == "disputed"


def test_gpu_wanted_rejected():
    c = classify("Куплю видеокарту RTX 3070", None, "videokarty")
    assert c.decision == "rejected"
    assert c.reason == "wanted"


def test_gpu_parts_rejected():
    c = classify("Видеокарта RTX 3080 не работает, на запчасти", None, "videokarty")
    assert c.decision == "rejected"
    assert c.reason == "parts"


def test_gpu_lot_disputed():
    c = classify("Видеокарты RTX 3060 и RTX 3070, оптом", None, "videokarty")
    assert c.decision == "disputed"


def test_cpu_accepted():
    c = classify("Процессор Intel Core i5-12400F", None, "protsessory")
    assert c.decision == "accepted"
    assert c.group_key.startswith("cpu/intel-i5-12400f")


def test_cpu_ryzen():
    c = classify("AMD Ryzen 7 5800X3D AM4", None, "protsessory")
    assert c.decision == "accepted"
    assert c.group_key.startswith("cpu/ryzen7-5800x3d")


def test_cpu_xeon():
    c = classify("Процессор Xeon E5-2680 v4", None, "protsessory")
    assert c.decision == "accepted"
    assert c.group_key.startswith("cpu/xeon-e5-2680v4")


def test_motherboard_accepted():
    c = classify("Материнская плата MSI B550M PRO AM4", None, "materinskie-platy")
    assert c.decision == "accepted"
    assert c.group_key.startswith("mb/am4")


def test_ram_accepted():
    c = classify("Оперативная память DDR4 16GB 3200MHz", None, "moduli-pamyati")
    assert c.decision == "accepted"
    assert c.group_key.startswith("ram/ddr4/16gb")


def test_ssd_accepted():
    c = classify("SSD Samsung 970 EVO NVMe 1TB", None, "zhestkie-diski")
    assert c.decision == "accepted"
    assert c.group_key.startswith("ssd/1tb")


def test_hdd_accepted():
    c = classify("Жесткий диск WD Blue 4TB", None, "zhestkie-diski")
    assert c.decision == "accepted"
    assert c.group_key.startswith("hdd/4tb")


def test_psu_accepted():
    c = classify("Блок питания Cougar GEX 850W 80 Plus Gold", None, "bloki-pitaniya")
    assert c.decision == "accepted"
    assert c.group_key.startswith("psu/850w")


def test_case_accepted():
    c = classify("Корпус для ПК ATX с подсветкой", None, "korpusa")
    assert c.decision == "accepted"
    assert c.group_key.startswith("case/atx")


def test_monitor_accepted():
    c = classify("Монитор 27 дюймов 1440p 165Hz", None, "monitory")
    assert c.decision == "accepted"
    assert c.group_key.startswith("monitor/27/1440p")


def test_monitor_inch_short():
    c = classify("Монитор Samsung 24\" 1080p", None, "monitory")
    assert c.decision == "accepted"
    assert c.group_key.startswith("monitor/24")


def test_not_component_rejected():
    c = classify("Ноутбук Lenovo IdeaPad", None, None)
    assert c.decision == "rejected"
    assert c.reason == "not_component"


def test_printer_rejected():
    c = classify("Принтер HP LaserJet", None, None)
    assert c.decision == "rejected"


def test_subcategory_conflict_disputed():
    c = classify("Видеокарты RTX 3060 и RTX 3070, оптом", None, "videokarty")
    assert c.decision == "disputed"
    assert c.confidence < 1.0


def test_version_fields():
    c = classify("Видеокарта Gigabyte Radeon RX 9070 XT AORUS ELITE 16G", None, "videokarty")
    assert c.classifier_version
    assert c.rules_version
    assert c.threshold_version
    import json
    data = json.loads(c.as_json())
    assert data["decision"] == c.decision
    assert data["group_key"] == c.group_key


def test_threshold_accept_reject_params():
    c = classify("Видеокарта RTX 3060", None, "videokarty")
    assert c.decision == "accepted"  # 0.72 + noun 0.10 = 0.82 >= 0.75
    c2 = classify("Видеокарта RTX 3060", None, "videokarty", accept=0.99)
    assert c2.decision == "disputed"


def test_negated_wanted_not_rejected():
    c = classify("Видеокарта RTX 3060 12GB, торг не нужен", None, "videokarty")
    assert c.decision == "accepted"
    assert c.intent == "sell"

