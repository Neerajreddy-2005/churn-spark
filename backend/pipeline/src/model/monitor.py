"""Compare one scored month with the data the model was trained on.

Three measures: input drift and score drift (PSI, the population stability index, against the
training rows) and, when the file says who churned, AUC on customers the model never saw in training.
The model is never replaced automatically: this only reports one of

    ok       nothing passed a limit                          -> keep the model
    warn     an input moved, the scores and the AUC did not  -> keep the model, a person looks at the input
    retrain  the scores moved or the AUC fell                -> a person retrains and compares the AUC first

    python -m src.model.monitor --snapshot-month 2026-10     # after scoring that month
"""
import argparse
import json
import logging
import math
import re
from datetime import datetime
from pathlib import Path

from pyspark.ml.evaluation import BinaryClassificationEvaluator
from pyspark.sql import functions as F

from src.config.settings import MODEL_DIR, MODEL_MONITORING_JSON, MODEL_SCORES_PATH, SILVER_PATH, SNAPSHOT_MONTH
from src.config.storage import cache, read_delta, uncache
from src.ingestion.spark_session import get_spark
from src.model.features import FEATURES, LABEL, NUMERIC, prepare
from src.output.evidence import write_evidence

REFERENCE_FILE = "reference.json"
SCORE = "risk_score"
# The usual rule of thumb for PSI: under 0.10 stable, 0.10 to 0.20 worth watching, 0.20 and over a real shift.
PSI_LIMIT = 0.20
AUC_DROP_LIMIT = 0.05
MIN_OUTCOMES = 50  # with fewer churners (or stayers) than this, the AUC is mostly noise
EMPTY_SHARE = 0.0001  # stands in for an empty group, whose logarithm does not exist


def psi(expected, actual):
    """expected and actual: {group: row count}. 0 means the same shares in every group."""
    total_e, total_a = sum(expected.values()), sum(actual.values())
    out = 0.0
    for group in expected.keys() | actual.keys():
        e = max(expected.get(group, 0) / total_e, EMPTY_SHARE)
        a = max(actual.get(group, 0) / total_a, EMPTY_SHARE)
        out += (a - e) * math.log(a / e)
    return out


def decide(input_psi, score_psi, auc_drop):
    """Returns (status, reasons). auc_drop is None while the outcome is not known."""
    moved = [f"input {c} moved (PSI {v:.2f})" for c, v in input_psi.items() if v >= PSI_LIMIT]
    serious = [f"scores moved (PSI {score_psi:.2f})"] if score_psi >= PSI_LIMIT else []
    if auc_drop is not None and auc_drop > AUC_DROP_LIMIT:
        serious.append(f"AUC fell by {auc_drop:.3f}")
    return ("retrain" if serious else "warn" if moved else "ok"), serious + moved


def group_counts(df, cuts):
    """{column: {group: rows}} in one pass. Columns in cuts are grouped by those cut points, others by value."""
    def group(column):
        if column not in cuts:
            return F.col(column).cast("string")
        # 0 = up to the first cut point, 1 = up to the second, ...; a null stays null
        return sum((F.col(column) > cut).cast("int") for cut in cuts[column]).cast("string")

    columns = [*FEATURES, SCORE]
    pairs = F.explode(F.array(*[
        F.struct(F.lit(c).alias("column"), F.coalesce(group(c), F.lit("missing")).alias("group")) for c in columns]))
    out = {c: {} for c in columns}
    for r in df.select(pairs.alias("p")).groupBy("p.column", "p.group").count().collect():
        out[r["column"]][r["group"]] = r["count"]
    return out


def build_reference(scored_train, auc_test, run_id):
    """What later months are compared with. scored_train: the training rows with their risk_score."""
    numeric = [*NUMERIC, SCORE]
    deciles = scored_train.approxQuantile(numeric, [i / 10 for i in range(1, 10)], 0.001)
    cuts = {c: sorted(set(values)) for c, values in zip(numeric, deciles)}
    return {"run_id": run_id, "auc_roc_test": auc_test, "cuts": cuts, "counts": group_counts(scored_train, cuts)}


def unseen_auc(rows):
    """AUC on customers outside the training set, or None when too few outcomes are known."""
    unseen = rows.filter(f"NOT in_training_set AND {LABEL} IS NOT NULL")
    counts = {r[LABEL]: r["count"] for r in unseen.groupBy(LABEL).count().collect()}
    if min(counts.get(0, 0), counts.get(1, 0)) < MIN_OUTCOMES:
        return None, sum(counts.values())
    evaluator = BinaryClassificationEvaluator(labelCol=LABEL, rawPredictionCol=SCORE, metricName="areaUnderROC")
    return round(evaluator.evaluate(unseen), 4), sum(counts.values())


def monitor_month(spark, snapshot_month=SNAPSHOT_MONTH, model_dir=MODEL_DIR, silver_path=SILVER_PATH,
                  scores_path=MODEL_SCORES_PATH, report_path=MODEL_MONITORING_JSON):
    reference_file = Path(model_dir) / REFERENCE_FILE
    if not reference_file.is_file():
        raise FileNotFoundError(f"{reference_file} is missing: train the model again, training writes it")
    reference = json.loads(reference_file.read_text(encoding="utf-8"))

    scores = read_delta(spark, scores_path).select(
        "customer_id", F.col(SCORE).cast("double").alias(SCORE), "in_training_set", "model_version")
    rows = cache(prepare(read_delta(spark, silver_path)).join(scores, "customer_id", "left"))
    versions = {r[0] for r in rows.select("model_version").distinct().collect()}
    if versions != {reference["run_id"]}:
        raise ValueError(f"This month was not fully scored with the model being monitored ({reference['run_id']}): "
                         f"found {sorted(map(str, versions))}. Score the month again first")

    counts = group_counts(rows, reference["cuts"])
    drift = {c: round(psi(reference["counts"][c], counts[c]), 4) for c in counts}
    score_psi = drift.pop(SCORE)
    auc, outcomes = unseen_auc(rows)
    auc_drop = None if auc is None else round(reference["auc_roc_test"] - auc, 4)
    status, reasons = decide(drift, score_psi, auc_drop)
    report = {
        "snapshot_month": snapshot_month, "timestamp": datetime.now().astimezone().isoformat(),
        "model_version": reference["run_id"], "customers": rows.count(),
        "status": status, "reasons": reasons,
        "score_psi": score_psi, "input_psi": dict(sorted(drift.items(), key=lambda p: -p[1])),
        "auc_at_training": reference["auc_roc_test"], "auc_this_month": auc, "auc_drop": auc_drop,
        "customers_with_outcome_not_in_training": outcomes,
        "limits": {"psi": PSI_LIMIT, "auc_drop": AUC_DROP_LIMIT},
    }
    uncache(rows)
    write_evidence(Path(report_path).name, report, Path(report_path).parent)
    return report


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--snapshot-month", default=SNAPSHOT_MONTH, help="yyyy-mm")
    args = parser.parse_args()
    if not re.fullmatch(r"\d{4}-\d{2}", args.snapshot_month):
        parser.error("--snapshot-month must look like 2026-10")
    session = get_spark()
    try:
        print(json.dumps(monitor_month(session, args.snapshot_month), indent=2))
    finally:
        session.stop()
