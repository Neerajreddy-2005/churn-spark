import json

import pytest

from src.model.features import NUMERIC, prepare
from src.model.monitor import (
    AUC_DROP_LIMIT, MIN_OUTCOMES, PSI_LIMIT, REFERENCE_FILE, SCORE, build_reference, decide, group_counts,
    monitor_month, psi, unseen_auc,
)
from tests.test_model import SILVER_COLUMNS, toy_df, toy_row


def with_scores(spark, silver, version="v1", in_training=False):
    rows = [(r["customer_id"], r["tenure_months"] / 100, in_training, version) for r in silver.collect()]
    return spark.createDataFrame(rows, ["customer_id", SCORE, "in_training_set", "model_version"])


def test_psi_by_hand():
    assert psi({"a": 50, "b": 50}, {"a": 5, "b": 5}) == 0  # shares count, not sizes
    assert psi({"a": 50, "b": 50}, {"a": 80, "b": 20}) == pytest.approx(0.4159, abs=1e-4)  # .3 ln 1.6 - .3 ln .4
    assert psi({"a": 100}, {"a": 50, "new": 50}) > PSI_LIMIT  # a value never seen in training counts
    assert psi({"a": 50, "b": 50}, {"a": 100}) > PSI_LIMIT  # so does one that disappeared


@pytest.mark.parametrize("inputs, score, drop, status", [
    ({"tenure_months": 0.19}, 0.19, 0.05, "ok"),
    ({"tenure_months": 0.20}, 0.05, None, "warn"),
    ({"tenure_months": 0.01}, 0.20, None, "retrain"),
    ({"tenure_months": 0.01}, 0.01, AUC_DROP_LIMIT + 0.01, "retrain"),
    ({"tenure_months": 0.01}, 0.01, -0.2, "ok"),  # a better AUC is not a problem
])
def test_decision_at_the_limits(inputs, score, drop, status):
    decided, reasons = decide(inputs, score, drop)
    assert decided == status and bool(reasons) == (status != "ok")


def test_groups_follow_the_training_cut_points(spark):
    rows = [toy_row(f"c{i}", "One year", 0, tenure) for i, tenure in enumerate([1, 10, 11, 20, 99, None])]
    silver = spark.createDataFrame(rows, SILVER_COLUMNS)
    df = prepare(silver).selectExpr("*", "0.5D AS risk_score")
    counts = group_counts(df, {"tenure_months": [10, 20], "monthly_charges": [50], SCORE: [0.5]})
    assert counts["tenure_months"] == {"0": 2, "1": 2, "2": 1, "missing": 1}
    assert counts["contract"] == {"One year": 6}
    assert sum(counts["partner"].values()) == 6


def test_auc_uses_only_unseen_customers_with_enough_known_outcomes(spark):
    def rows(n, trained, flipped=False):
        return [(float(i % 2 != flipped), i % 2, trained) for i in range(n)]

    columns = f"{SCORE} double, churn_flag int, in_training_set boolean"
    enough = 2 * MIN_OUTCOMES
    # perfect on unseen customers, always wrong on training ones: only the first may count
    df = spark.createDataFrame(rows(enough, False) + rows(enough, True, flipped=True), columns)
    assert unseen_auc(df) == (1.0, enough)
    assert unseen_auc(spark.createDataFrame(rows(enough - 2, False), columns)) == (None, enough - 2)
    assert unseen_auc(spark.createDataFrame([(0.5, None, False)], columns)) == (None, 0)


def test_missing_reference_is_explained(tmp_path):
    with pytest.raises(FileNotFoundError, match="train the model again"):
        monitor_month(None, model_dir=tmp_path)


@pytest.mark.integration  # writes Delta: slow on a laptop
def test_month_end_to_end(spark, tmp_path):
    silver = toy_df(spark, 200)
    training = prepare(silver).join(with_scores(spark, silver), "customer_id")
    reference = build_reference(training, 0.8, "v1")
    assert set(reference["cuts"]) == {*NUMERIC, SCORE}
    (tmp_path / REFERENCE_FILE).write_text(json.dumps(reference), encoding="utf-8")

    def month(name, data, version="v1"):
        data.write.format("delta").save((tmp_path / name / "silver").as_posix())
        with_scores(spark, data, version).write.format("delta").save((tmp_path / name / "scores").as_posix())
        return monitor_month(spark, name, tmp_path, tmp_path / name / "silver", tmp_path / name / "scores",
                             tmp_path / name / "report.json")

    same = month("same", silver)
    assert (same["score_psi"], max(same["input_psi"].values())) == (0, 0)
    moved = month("moved", silver.withColumn("contract", silver["gender"]))  # a value training never had
    assert next(iter(moved["input_psi"])) == "contract"
    assert any("contract" in reason for reason in moved["reasons"])
    assert json.loads((tmp_path / "moved" / "report.json").read_text(encoding="utf-8")) == moved
    with pytest.raises(ValueError, match="Score the month again"):
        month("stale", silver, version="an older model")
