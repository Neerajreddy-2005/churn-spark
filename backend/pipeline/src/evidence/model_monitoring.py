"""Proof that monitoring stays quiet on a normal month and speaks up on a drifted one.

One model, trained on the real IBM file, then scored and monitored on the six months of
monthly_data.py and on two copies of the second month broken on purpose. All but the first are SYNTHETIC.

    python -m src.evidence.model_monitoring
"""
import csv
import random
import tempfile
import time
from datetime import datetime
from pathlib import Path

from src.evidence.monthly_data import SEED, write_months
from src.ingestion.bronze_loader import load_bronze
from src.ingestion.spark_session import get_spark
from src.model.monitor import monitor_month
from src.model.score import score_customers, write_scores
from src.model.train import train_and_evaluate
from src.output.evidence import write_evidence
from src.transformations.silver import write_silver


def drift_inputs(rows, rng):
    """A price rise of 30% for everyone, and half of the long contracts moved to month-to-month."""
    for r in rows:
        r["MonthlyCharges"] = f"{float(r['MonthlyCharges']) * 1.3:.2f}"
        if r["Contract"] != "Month-to-month" and rng.random() < 0.5:
            r["Contract"] = "Month-to-month"


def drift_outcomes(rows, rng):
    """Same customers, but half of the outcomes are shuffled: who leaves no longer follows the old pattern."""
    chosen = rng.sample(rows, len(rows) // 2)
    outcomes = [r["Churn"] for r in chosen]
    rng.shuffle(outcomes)
    for r, churn in zip(chosen, outcomes):
        r["Churn"] = churn


def write_drifted(source, target, change):
    with open(source, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    change(rows, random.Random(SEED))
    with open(target, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    return target


def run(spark, root):
    root = Path(root)
    files = write_months(root / "raw")
    first, normal = list(files)[:2]
    files["inputs_drifted"] = write_drifted(files[normal], root / "raw" / "inputs.csv", drift_inputs)
    files["outcomes_drifted"] = write_drifted(files[normal], root / "raw" / "outcomes.csv", drift_outcomes)
    reports = {}
    for name, path in files.items():
        load_bronze(spark, path, root / "bronze")
        write_silver(spark, root / "bronze", root / "silver")
        if name == first:
            train_and_evaluate(spark, root / "silver", root / "model", root / "model_metrics.json", run_id="monitoring-proof")
        write_scores(score_customers(spark, root / "model", root / "silver"), root / "scores")
        reports[name] = monitor_month(spark, name, root / "model", root / "silver", root / "scores", root / f"{name}.json")
    return {"trained_on": first, "normal_month": normal, "broken_from": normal, "reports": reports}


if __name__ == "__main__":
    start = time.perf_counter()
    session = get_spark()
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            result = run(session, tmp)
    finally:
        session.stop()
    statuses = {name: r["status"] for name, r in result["reports"].items()}
    result = {"timestamp": datetime.now().astimezone().isoformat(), "seconds": round(time.perf_counter() - start, 1),
              "first_month_is_real_file": True, "everything_else": "SYNTHETIC", "statuses": statuses} | result
    write_evidence("model_monitoring_proof.json", result)
    for name, r in result["reports"].items():
        top, value = next(iter(r["input_psi"].items()))
        print(f"{name:<17}{r['status']:<9}score PSI {r['score_psi']:.4f}  top input {top} {value:.4f}  "
              f"AUC {r['auc_this_month']} (n={r['customers_with_outcome_not_in_training']})  {'; '.join(r['reasons'])}")
    ok = (statuses[result["normal_month"]] == "ok"
          and statuses["inputs_drifted"] != "ok" and statuses["outcomes_drifted"] == "retrain")
    raise SystemExit(0 if ok else 1)
