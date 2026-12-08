"""Тесты этапа 6: калибровка порогов и теневая модель."""
import dataclasses
import json

from analytics import calibrate, classify, config, model
from analytics.store import Store
from tests.test_analytics_stage4 import make_ad, seed_classified


def _insert_label(store, ad_id, decision, group, classifier_decision, score):
    features = {"classifier_decision": classifier_decision, "confidence_raw": score}
    store.connection.execute(
        """
        INSERT INTO labels(ad_id, decision, group_key, features_json, source, created_at)
        VALUES(?, ?, ?, ?, 'audit', 1.0)
        """,
        (ad_id, decision, group, json.dumps(features)),
    )
    store.connection.commit()


def test_calibrate_recommends_threshold(tmp_path):
    path = tmp_path / "analytics.sqlite3"
    cfg = config.AnalyticsConfig(db_path=path)
    with Store(path) as store:
        # 12 корректных accepted (score .9), 2 ошибочных accepted (score .6),
        # 10 rejected классификатором, из них 1 ложный (score .2)
        n = 0
        for _ in range(12):
            n += 1
            seed_classified(store, make_ad(n), now=100.0)
            _insert_label(store, str(n), "accepted", "gpu/rtx3060", "accepted", 0.9)
        for _ in range(2):
            n += 1
            seed_classified(store, make_ad(n), now=100.0)
            _insert_label(store, str(n), "rejected", None, "accepted", 0.6)
        for i in range(10):
            n += 1
            seed_classified(store, make_ad(n), now=100.0)
            human = "accepted" if i == 0 else "rejected"
            _insert_label(store, str(n), human, "gpu/rtx3060" if human == "accepted" else None, "rejected", 0.2)

        report = calibrate.build_report(store, cfg)
        assert report["labels_with_classifier"] == 24
        assert report["suggested_accept"] == 0.65
        assert report["sufficient_data"] is False  # 24 < 30 — автоматически не применяем

        version = calibrate.apply_thresholds(store, 0.65)
        assert version.startswith("cal-")
        from analytics.db import get_meta
        assert get_meta(store.connection, "threshold_accept") == "0.65"
        assert get_meta(store.connection, "threshold_version") == version


def test_calibrate_insufficient_data(tmp_path):
    path = tmp_path / "analytics.sqlite3"
    with Store(path) as store:
        seed_classified(store, make_ad(5), now=100.0)
        _insert_label(store, "5", "accepted", "gpu/rtx3060", "accepted", 0.9)
        report = calibrate.build_report(store, config.AnalyticsConfig(db_path=path))
        assert report["sufficient_data"] is False
        assert report["suggested_accept"] is None  # predicted < 10


def _nb_rows():
    rows = []
    gpu_texts = [
        "видеокарта rtx 3060 память геймерская",
        "видеокарта gtx 1660 super охлаждение",
        "видеокарта radeon rx 570 тихая",
    ]
    cpu_texts = [
        "процессор intel core i5 сокет материнская плата",
        "процессор ryzen 5 охлаждение кулер",
        "процессор xeon серверный сокет",
    ]
    reject_texts = [
        "куплю видеокарту дорого срочно",
        "ремонт компьютеров настройка услугa",
        "ноутбук продам чехол клавиатура",
    ]
    for text in gpu_texts * 12:
        rows.append((model._tokens(text), "gpu"))
    for text in cpu_texts * 12:
        rows.append((model._tokens(text), "cpu"))
    for text in reject_texts * 12:
        rows.append((model._tokens(text), "reject"))
    return rows


def test_shadow_model_train_predict_and_save(tmp_path):
    artifact = model.train(_nb_rows())
    assert artifact is not None
    assert set(artifact["classes"]) == {"gpu", "cpu", "reject"}

    pred = model.predict(artifact, "Видеокарта RTX 3060 охлаждение")
    assert pred is not None and pred[0] == "gpu" and pred[1] > 0.5
    pred_cpu = model.predict(artifact, "Процессор Ryzen сокет кулер")
    assert pred_cpu is not None and pred_cpu[0] == "cpu"

    target = tmp_path / "model.json"
    model.save(artifact, target)
    loaded = model.load(target)
    assert loaded["classes"].keys() == artifact["classes"].keys()

    # Мало данных — модель не обучается
    assert model.train(_nb_rows()[:10]) is None


def test_shadow_columns_and_collector_decision_unchanged(tmp_path, monkeypatch):
    path = tmp_path / "analytics.sqlite3"
    artifact = model.train(_nb_rows())
    model_path = tmp_path / "analytics_model.json"
    model.save(artifact, model_path)
    monkeypatch.setattr(model, "MODEL_PATH", model_path)

    cfg = dataclasses.replace(config.AnalyticsConfig(), enabled=True, db_path=path)
    from analytics import collector
    collector._SHADOW_CACHE.update({"mtime": None, "artifact": None})

    with Store(path) as store:
        ad = make_ad(31)
        store.upsert_ad(ad, now=100.0)
        decision = collector.process_ad_record(store, cfg, ad, now=100.0)
        row = store.connection.execute(
            "SELECT decision, model_group, model_confidence FROM ads WHERE ad_id='31'"
        ).fetchone()
        assert decision == "accepted"
        assert row["decision"] == "accepted"  # тень не меняет решение правил
        assert row["model_group"] == "gpu"
        assert row["model_confidence"] is not None

        # Без артефакта модельные колонки остаются пустыми, правила работают
        model_path.unlink()
        ad2 = make_ad(32)
        store.upsert_ad(ad2, now=100.0)
        collector.process_ad_record(store, cfg, ad2, now=100.0)
        row2 = store.connection.execute(
            "SELECT model_group FROM ads WHERE ad_id='32'"
        ).fetchone()
        assert row2["model_group"] is None
