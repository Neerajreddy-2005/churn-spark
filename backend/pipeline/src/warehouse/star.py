import argparse
import logging
import re
import time
import uuid
from datetime import datetime
from pathlib import Path

from pyspark.sql import Window
from pyspark.sql import functions as F

from src.config.storage import delta_exists, delta_table, read_delta, write_delta
from src.config.settings import SILVER_PATH, SNAPSHOT_MONTH, WAREHOUSE_DIR
from src.ingestion.spark_session import get_spark
from src.output.evidence import write_evidence

logger = logging.getLogger(__name__)

CUSTOMER_ATTRS = ["gender", "senior_citizen", "partner", "dependents"]
# A change in any of these starts a new customer version. Contract is also in dim_service_profile;
# it is repeated here because "which contract did they have, and when" is asked of the customer.
TRACKED = [*CUSTOMER_ATTRS, "contract"]
OPEN_DATE_KEY = 99991231  # valid_to of a version that is still current
# service_profile_key = xxhash64(concat_ws('|', <these columns in this order, cast to string>))
PROFILE_COLUMNS = [
    "contract", "internet_service", "phone_service", "multiple_lines", "online_security",
    "online_backup", "device_protection", "tech_support", "streaming_tv", "streaming_movies",
    "paperless_billing", "payment_method",
]


def month_key(month):
    """'2026-10' -> 20261001 (first day of the month as yyyymmdd)."""
    parsed = datetime.strptime(month, "%Y-%m")
    return parsed.year * 10000 + parsed.month * 100 + 1


def _path(warehouse_dir, table):
    return (Path(warehouse_dir) / table).resolve().as_posix()


def _read(spark, path):
    return read_delta(spark, path)


def _with_profile_key(df):
    text = [F.col(c).cast("string") for c in PROFILE_COLUMNS]
    return df.withColumn("service_profile_key", F.xxhash64(F.concat_ws("|", *text)))


def build_dim_date(spark):
    dates = spark.sql(
        "SELECT explode(sequence(to_date('2020-01-01'), to_date('2030-12-31'), interval 1 day)) AS full_date"
    )
    return dates.select(
        F.date_format("full_date", "yyyyMMdd").cast("int").alias("date_key"),
        "full_date",
        F.year("full_date").cast("smallint").alias("year"),
        F.quarter("full_date").cast("tinyint").alias("quarter"),
        F.month("full_date").cast("tinyint").alias("month"),
        F.date_format("full_date", "MMMM").alias("month_name"),
        F.date_format("full_date", "yyyy-MM").alias("year_month"),
        (F.dayofmonth("full_date") == 1).alias("is_month_start"),
    )


def customer_versions(history):
    """SCD type 2: one row per period in which a customer's TRACKED values stayed the same.

    history has one row per customer per loaded month. A new version starts when a value changes or
    when the customer was missing from the previous loaded month (left and came back). valid_from is
    inclusive, valid_to exclusive. The key depends only on the customer and valid_from, so building
    twice from the same months gives the same keys.
    """
    months = history.select("snapshot_date_key").distinct().select(
        "snapshot_date_key",
        F.row_number().over(Window.orderBy("snapshot_date_key")).alias("month_no"),
        F.lead("snapshot_date_key", 1, OPEN_DATE_KEY).over(Window.orderBy("snapshot_date_key")).alias("next_month"),
    )
    by_month = Window.partitionBy("customer_id").orderBy("month_no")
    values = F.struct(*TRACKED)
    same = (F.lag("month_no").over(by_month) == F.col("month_no") - 1) & F.lag(values).over(by_month).eqNullSafe(values)
    versions = (
        history.join(F.broadcast(months), "snapshot_date_key")
        .withColumn("starts", F.when(same, 0).otherwise(1))
        .withColumn("version", F.sum("starts").over(by_month))
        .groupBy("customer_id", "version", *TRACKED)
        .agg(F.min("snapshot_date_key").alias("valid_from_date_key"),
             F.max("snapshot_date_key").alias("last_month"),
             F.max("next_month").alias("valid_to_date_key"))
    )
    customer = Window.partitionBy("customer_id")
    return versions.select(
        F.xxhash64("customer_id", "valid_from_date_key").alias("customer_key"),
        "customer_id", *TRACKED, "valid_from_date_key", "valid_to_date_key",
        (F.col("valid_to_date_key") == OPEN_DATE_KEY).alias("is_current"),
        F.min("valid_from_date_key").over(customer).alias("first_seen_date_key"),
        F.max("last_month").over(customer).alias("last_seen_date_key"),
    )


def build_dim_customer(spark, silver, history_path, path, date_key):
    """Replace one month in the attribute history, then derive every version from it again."""
    month = (silver.select("customer_id", *TRACKED).dropDuplicates(["customer_id"])
             .withColumn("snapshot_date_key", F.lit(date_key)))
    replace = f"snapshot_date_key = {date_key}" if delta_exists(spark, history_path) else None
    write_delta(month, history_path, partition_by="snapshot_date_key", replace_where=replace)
    write_delta(customer_versions(_read(spark, history_path)), path, overwrite_schema=True)


def upsert_dim_service_profile(spark, silver, path):
    """Junk dimension: one row per distinct combination, insert-if-absent."""
    source = (_with_profile_key(silver).select("service_profile_key", *PROFILE_COLUMNS)
              .dropDuplicates(["service_profile_key"]))
    if not delta_exists(spark, path):
        write_delta(source, path)
        return
    (delta_table(spark, path).alias("t")
        .merge(source.alias("s"), "t.service_profile_key = s.service_profile_key")
        .whenNotMatchedInsertAll()
        .execute())


def write_fact_snapshot(spark, silver, customer_path, path, date_key, run_id, is_synthetic=False):
    """Write one month, and point later months at the right customer version: loading or correcting
    an older month can move where their versions start."""
    versions = _read(spark, customer_path).select(
        "customer_id", "customer_key", "valid_from_date_key", "valid_to_date_key")
    rows = _with_profile_key(silver).select(
        F.lit(date_key).alias("snapshot_date_key"),
        "customer_id",
        "service_profile_key",
        "tenure_months",
        "tenure_band",
        "addon_service_count",
        F.col("monthly_charges").cast("decimal(8,2)").alias("monthly_charges"),
        F.col("total_charges").cast("decimal(10,2)").alias("total_charges"),
        "total_charges_imputed",
        "churn_flag",
        F.lit(None).cast("decimal(5,4)").alias("risk_score"),
        F.lit(None).cast("string").alias("risk_band"),
        F.lit(is_synthetic).alias("is_synthetic"),
        F.lit(run_id).alias("run_id"),
    )
    exists = delta_exists(spark, path)
    if exists:
        later = _read(spark, path).filter(F.col("snapshot_date_key") > date_key)
        rows = rows.unionByName(later.drop("customer_key"))
    valid = ((F.col("snapshot_date_key") >= F.col("valid_from_date_key"))
             & (F.col("snapshot_date_key") < F.col("valid_to_date_key")))
    fact = (rows.join(versions, "customer_id").filter(valid)
            .select("snapshot_date_key", "customer_key", *[c for c in rows.columns if c != "snapshot_date_key"]))
    write_delta(fact, path, partition_by="snapshot_date_key",
                replace_where=f"snapshot_date_key >= {date_key}" if exists else None)


def _drop_format_without_history(spark, path, date_key):
    """A warehouse from before the customer history has no customer_id in the fact and can't be extended.
    If this build reloads its only month, nothing is lost by starting again; otherwise stop."""
    fact = path("fact_customer_snapshot")
    if not delta_exists(spark, fact) or "customer_id" in _read(spark, fact).columns:
        return
    others = [r[0] for r in _read(spark, fact).select("snapshot_date_key").distinct().collect() if r[0] != date_key]
    if others:
        raise ValueError(f"This warehouse was built before customer history and also holds {sorted(others)}. "
                         "Delete the warehouse tables and load every month again, oldest first.")
    write_delta(_read(spark, fact).limit(0).withColumn("customer_id", F.lit(None).cast("string")), fact,
                overwrite_schema=True, partition_by="snapshot_date_key")


def build_warehouse(spark, silver_path=SILVER_PATH, warehouse_dir=WAREHOUSE_DIR,
                    snapshot_month=SNAPSHOT_MONTH, run_id=None, is_synthetic=False):
    run_id = run_id or uuid.uuid4().hex
    date_key = month_key(snapshot_month)
    silver = _read(spark, Path(silver_path).resolve().as_posix())

    def path(table):
        return _path(warehouse_dir, table)

    _drop_format_without_history(spark, path, date_key)
    build_dim_customer(spark, silver, path("customer_history"), path("dim_customer"), date_key)
    upsert_dim_service_profile(spark, silver, path("dim_service_profile"))
    # dim_date is deterministic (fixed 2020-2030 range), so build it once; delete the
    # table to rebuild it if the range ever changes.
    if not delta_exists(spark, path("dim_date")):
        write_delta(build_dim_date(spark).coalesce(1), path("dim_date"), overwrite_schema=True)
    write_fact_snapshot(spark, silver, path("dim_customer"), path("fact_customer_snapshot"),
                        date_key, run_id, is_synthetic)

    counts = {t: _read(spark, path(t)).count() for t in (
        "dim_customer", "dim_service_profile", "dim_date", "fact_customer_snapshot")}
    counts["fact_customer_snapshot_month"] = _read(spark, path("fact_customer_snapshot")).filter(
        F.col("snapshot_date_key") == date_key).count()
    logger.info("Warehouse built in %s: %s", warehouse_dir, counts)
    return counts


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot-month", default=SNAPSHOT_MONTH, help="yyyy-mm")
    args = parser.parse_args()
    if not re.fullmatch(r"\d{4}-\d{2}", args.snapshot_month):
        parser.error("--snapshot-month must look like 2026-10")
    start = time.perf_counter()
    spark = get_spark()
    try:
        run_id = uuid.uuid4().hex
        counts = build_warehouse(spark, snapshot_month=args.snapshot_month, run_id=run_id)
        elapsed = time.perf_counter() - start
        for name, n in counts.items():
            print(f"{name}: {n}")
        print(f"Snapshot month: {args.snapshot_month}")
        print(f"Elapsed seconds: {elapsed:.1f}")
        write_evidence("warehouse_build.json", {
            "run_id": run_id, "snapshot_month": args.snapshot_month,
            "timestamp": datetime.now().astimezone().isoformat(),
            "rows": counts, "seconds": round(elapsed, 1),
        })
    finally:
        spark.stop()
