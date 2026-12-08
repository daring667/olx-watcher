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


def test_real_olx_gpu_and_cpu_descriptions_not_hijacked():
    # «жестко не эксплуатировалась» не должно распознаваться как HDD
    rx570 = classify(
        "Sapphire Pulse Rx 570",
        "Видеокарта Sapphire Pulse Rx 570 8Gb. НЕ МАЙНИЛАСЬ, жестко не эксплуатировалась.<br />Цена 50к.",
        "videokarty",
    )
    assert rx570.decision == "accepted"
    assert rx570.group_key == "gpu/rx570/8gb"

    # «мониторы 144/165/180 Гц» и «Комплектация: полная» в описании GPU не делают лот
    rtx3080 = classify(
        "RTX 3080 Gigabyte Gaming OC 10GB",
        "Продаю видеокарту.<br />Отлично раскрывает мониторы 144/165/180 Гц для 2K (1440p).<br />Комплектация: [полная].",
        "videokarty",
    )
    assert rtx3080.decision == "accepted"
    assert rtx3080.group_key == "gpu/rtx3080/10gb"

    # «Минимальная мощность блока питания: 450 Вт» в описании GPU не делает конфликт с PSU
    gtx1660s = classify(
        "Видеокарта GTX 1660 Super",
        "Palit GTX 1660 Super 6 ГБ.<br />Минимальная мощность блока питания, не менее: 450 Вт",
        "videokarty",
    )
    assert gtx1660s.decision == "accepted"
    assert gtx1660s.group_key == "gpu/gtx1660-super/6gb"

    # Ryzen 5 7500F + «Поддержка памяти: DDR5» + «В комплекте ничего нет»
    ryzen7500f = classify(
        "Продам камень Ryzen 5 7500F (реальному клиенту уступлю)",
        "В комплекте ничего нет.<br />AMD Ryzen 5 7500F (OEM)<br />Сокет: AM5<br />Поддержка памяти: DDR5",
        "protsessory",
    )
    assert ryzen7500f.decision == "accepted"
    assert ryzen7500f.group_key == "cpu/ryzen5-7500f"

    # Arc A770, Radeon 5700XT, неявный RTX 3060 Ti, R9 290, держатель видеокарты
    assert classify("Видеокарта arc a770 16gb", None, "videokarty").group_key == "gpu/arc-a770/16gb"
    assert classify("Видеокарта Radeon 5700XT 8GB Sapphire Nitro+", None, "videokarty").group_key == "gpu/rx5700-xt/8gb"
    assert classify("Видеокарта ASUS 3060 TI 8G", None, "videokarty").group_key == "gpu/rtx3060-ti/8gb"
    assert classify("Видеокарта R9 290", None, "videokarty").group_key == "gpu/r9-290"
    assert classify("Держатель для видеокарты (Подставка 2-5 см)", None, "videokarty").decision == "rejected"

    # Настоящий комплект в заголовке всё ещё disputed
    combo = classify("Комплект am4: Ryzen 5600 + мать и башня", None, "materinskie-platy")
    assert combo.decision == "disputed"
    assert combo.reason == "multiple_items"




def test_old_geforce_7600_gt_is_not_rx7600():
    # Реальный случай: «Видеокарта MSI GeForce 7600 GT» за 2 000 ₸ попадала в rx7600
    c = classify("Видиокарта MSI GeForce 7600 GT", None, "videokarty")
    assert c.group_key == "gpu/gt7600"
    assert classify("Видеокарта RX 7600 8GB", None, "videokarty").group_key == "gpu/rx7600/8gb"
    assert classify("Видеокарта GeForce 7600", None, "videokarty").group_key == "gpu/gtx7600"
    assert classify("Видеокарта 4070 12GB", None, "videokarty").group_key == "gpu/rtx4070/12gb"


def test_rx_vega_not_rtx2060():
    # Реальный случай: в описании Vega 64 продавец упомянул RTX2060 как аналог
    c = classify("Видеокарта RX VEGA 64 8GB Мощная Игровая Видеокарта",
                 "Radeon RX Vega 64. Производительность RTX2060, аналог 2060", "videokarty")
    assert c.group_key == "gpu/rx-vega64/8gb"
    assert c.decision == "accepted"
