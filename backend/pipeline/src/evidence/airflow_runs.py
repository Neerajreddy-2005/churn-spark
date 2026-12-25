"""Proof of the Airflow run: every attempt of every task, the alerts, the monitoring and the history it built.

Runs inside the Airflow container (from backend/pipeline, after the months are loaded):

    docker compose exec -T -w /opt/churn airflow /opt/pipeline/bin/python -m src.evidence.airflow_runs > data/evidence/airflow_runs.json
"""
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from src.config.storage import read_delta
from src.evidence.customer_history import CONTRACT_IN_MONTH, expected_contracts
from src.ingestion.spark_session import get_spark

DATA = Path("/churn-data")
AIRFLOW_DB = "file:/opt/airflow/db/airflow.db?mode=ro"
# A task's latest attempt is in task_instance, the earlier ones in task_instance_history.
ATTEMPTS = """
SELECT substr(r.logical_date, 1, 7), t.task_id, t.try_number, t.state, round(t.duration, 1), t.start_date
FROM (SELECT dag_id, run_id, task_id, try_number, state, duration, start_date FROM task_instance
      UNION SELECT dag_id, run_id, task_id, try_number, state, duration, start_date FROM task_instance_history) t
JOIN dag_run r ON r.dag_id = t.dag_id AND r.run_id = t.run_id
WHERE t.dag_id = 'churn_monthly' AND t.start_date IS NOT NULL ORDER BY t.start_date
"""


def airflow_part():
    db = sqlite3.connect(AIRFLOW_DB, uri=True)
    runs = dict(db.execute("SELECT substr(logical_date, 1, 7), state FROM dag_run WHERE dag_id = 'churn_monthly' ORDER BY 1"))
    columns = ("month", "task", "try", "state", "seconds", "started_utc")
    attempts = [dict(zip(columns, row)) for row in db.execute(ATTEMPTS)]
    alerts = DATA / "alerts.jsonl"
    return {"months": runs, "attempts": attempts,
            "not_successful": [a for a in attempts if a["state"] not in ("success", "skipped")],
            "alerts": [json.loads(line) for line in alerts.read_text(encoding="utf-8").splitlines()] if alerts.exists() else []}


def monitoring_part(months):
    keep = ("status", "reasons", "model_version", "customers", "score_psi", "auc_at_training", "auc_this_month")
    reports = {m: json.loads((DATA / m / "evidence" / "model_monitoring.json").read_text(encoding="utf-8")) for m in months}
    return {m: {k: r[k] for k in keep} for m, r in reports.items()}


def history_part(spark, months):
    """The shared warehouse against each month's own CSV file, read without Spark."""
    for table in ("dim_customer", "dim_date"):
        read_delta(spark, DATA / "warehouse" / table).createOrReplaceTempView(table)
    quoted = ", ".join(f"'{m}'" for m in months)
    rows = [tuple(r) for r in spark.sql(CONTRACT_IN_MONTH.format(months=quoted)).collect()]
    expected = expected_contracts({m: DATA / m / "raw" / "Telco-Customer-Churn.csv" for m in months})
    return {"customer_months_checked": len(expected),
            "customer_months_wrong": len(set(rows) ^ expected) + len(rows) - len(set(rows)),
            "customers": len({e[1] for e in expected}),
            "versions": read_delta(spark, DATA / "warehouse" / "dim_customer").count(),
            "fact_rows": read_delta(spark, DATA / "warehouse" / "fact_customer_snapshot").count()}


if __name__ == "__main__":
    result = {"timestamp": datetime.now().astimezone().isoformat(), "first_month_is_real_file": True,
              "later_months": "SYNTHETIC"} | airflow_part()
    result["monitoring"] = monitoring_part(result["months"])
    session = get_spark()
    try:
        result["history"] = history_part(session, list(result["months"]))
    finally:
        session.stop()
    print(json.dumps(result, indent=2))
    sys.exit(1 if result["history"]["customer_months_wrong"] else 0)
