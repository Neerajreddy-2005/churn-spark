"""Proof that dim_customer keeps history: six months in, every month's contracts back out.

Builds a separate warehouse in a temporary folder from the files of monthly_data.py. The expected
contract of every customer in every month is read from the CSV files in plain Python, without Spark.

    python -m src.evidence.customer_history
"""
import csv
import tempfile
import time
from datetime import datetime
from pathlib import Path

from pyspark.sql import functions as F

from src.config.storage import read_delta
from src.evidence.monthly_data import (
    CONTRACT_CHANGES, LEAVERS, NEW_CUSTOMERS, RETURNERS, SEED, write_months,
)
from src.ingestion.bronze_loader import load_bronze
from src.ingestion.spark_session import get_spark
from src.output.evidence import write_evidence
from src.transformations.silver import write_silver
from src.warehouse.star import build_warehouse, month_key

CONTRACT_IN_MONTH = """
SELECT d.year_month, c.customer_id, c.contract
FROM dim_customer c JOIN dim_date d
  ON d.is_month_start AND d.date_key >= c.valid_from_date_key AND d.date_key < c.valid_to_date_key
WHERE d.year_month IN ({months})
"""


def expected_contracts(files):
    out = set()
    for month, path in files.items():
        with open(path, newline="", encoding="utf-8") as f:
            out |= {(month, r["customerID"], r["Contract"]) for r in csv.DictReader(f)}
    return out


def _state(spark, warehouse):
    """Everything a reload must leave unchanged (run_id says who wrote a row, so it may change)."""
    dim = {tuple(r) for r in read_delta(spark, warehouse / "dim_customer").collect()}
    fact = {tuple(r) for r in read_delta(spark, warehouse / "fact_customer_snapshot").drop("run_id").collect()}
    return dim, fact


def run(spark, root):
    root = Path(root)
    warehouse = root / "warehouse"
    files = write_months(root / "raw")
    first = next(iter(files))

    def load(month):
        load_bronze(spark, files[month], root / "bronze")
        write_silver(spark, root / "bronze", root / "silver")
        build_warehouse(spark, root / "silver", warehouse, month, f"history-{month}", is_synthetic=month != first)

    for month in files:
        load(month)
    before = _state(spark, warehouse)
    for table in ("dim_customer", "dim_date"):
        read_delta(spark, warehouse / table).createOrReplaceTempView(table)
    months = ", ".join(f"'{m}'" for m in files)
    rows = [tuple(r) for r in spark.sql(CONTRACT_IN_MONTH.format(months=months)).collect()]
    expected = expected_contracts(files)
    current = [r[0] for r in read_delta(spark, warehouse / "dim_customer").filter("is_current").select("customer_id").collect()]
    fact = read_delta(spark, warehouse / "fact_customer_snapshot")
    orphans = fact.join(read_delta(spark, warehouse / "dim_customer"), "customer_key", "left_anti").count()

    middle = list(files)[2]
    load(middle)
    last = list(files)[-1]
    return {
        "months": list(files), "synthetic_months": list(files)[1:],
        "rows_per_month": {m: sum(1 for e in expected if e[0] == m) for m in files},
        "changes_per_synthetic_month": {"contract": CONTRACT_CHANGES, "left": LEAVERS, "returned": RETURNERS,
                                        "new": NEW_CUSTOMERS, "seed": SEED},
        "customers": len({e[1] for e in expected}), "versions": len(before[0]),
        "customer_months_checked": len(expected),
        "customer_months_wrong": len(set(rows) ^ expected) + len(rows) - len(set(rows)),
        "current_versions_match_last_month": sorted(current) == sorted(e[1] for e in expected if e[0] == last),
        "fact_rows": fact.count(), "fact_rows_without_version": orphans,
        "reloaded_month": middle, "reload_changed_nothing": _state(spark, warehouse) == before,
        "synthetic_flag_months": sorted(r[0] for r in fact.filter("is_synthetic").select("snapshot_date_key").distinct().collect())
        == [month_key(m) for m in list(files)[1:]],
    }


if __name__ == "__main__":
    start = time.perf_counter()
    session = get_spark()
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            result = run(session, tmp)
    finally:
        session.stop()
    result |= {"timestamp": datetime.now().astimezone().isoformat(), "seconds": round(time.perf_counter() - start, 1)}
    write_evidence("customer_history.json", result)
    for key, value in result.items():
        print(f"{key}: {value}")
    ok = (not result["customer_months_wrong"] and not result["fact_rows_without_version"]
          and result["current_versions_match_last_month"] and result["reload_changed_nothing"])
    raise SystemExit(0 if ok else 1)
