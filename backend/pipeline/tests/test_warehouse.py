import logging
import socket

import pytest
from pyspark.sql import functions as F

from src.config.settings import DQ_RESULTS_PATH, GOLD_DIR, RAW_CSV, SILVER_PATH
from src.config.sqlserver import jdbc_options, jdbc_url
from src.output.sqlserver_setup import drop_database, run_ddl, split_batches
from src.output.sqlserver_writer import load_and_check
from src.warehouse.star import (
    OPEN_DATE_KEY, TRACKED, build_dim_customer, build_dim_date, build_warehouse, customer_versions, month_key,
    upsert_dim_service_profile, write_fact_snapshot,
)

SILVER_COLUMNS = [
    "customer_id", "gender", "senior_citizen", "partner", "dependents", "tenure_months",
    "phone_service", "multiple_lines", "internet_service", "online_security", "online_backup",
    "device_protection", "tech_support", "streaming_tv", "streaming_movies", "contract",
    "paperless_billing", "payment_method", "monthly_charges", "total_charges",
    "total_charges_imputed", "churn_flag", "tenure_band", "addon_service_count",
]


def silver_row(customer_id, **over):
    row = dict(
        customer_id=customer_id, gender="Female", senior_citizen=False, partner=True,
        dependents=False, tenure_months=5, phone_service=True, multiple_lines="No",
        internet_service="DSL", online_security="No", online_backup="Yes",
        device_protection="No", tech_support="No", streaming_tv="No", streaming_movies="No",
        contract="Month-to-month", paperless_billing=True, payment_method="Mailed check",
        monthly_charges=29.85, total_charges=149.25, total_charges_imputed=False,
        churn_flag=0, tenure_band="0-12", addon_service_count=1,
    )
    row.update(over)
    return tuple(row[c] for c in SILVER_COLUMNS)


def table(spark, wh, name):
    return spark.read.format("delta").load((wh / name).resolve().as_posix())


# ---- unit ----

def silver_df(spark, rows):
    return spark.createDataFrame(rows, SILVER_COLUMNS)


def build_month(spark, wh, rows, month, run_id):
    """Dims + fact for one month, without the (slow, unchanged) dim_date build."""
    df, key = silver_df(spark, rows), month_key(month)
    customer = (wh / "dim_customer").resolve().as_posix()
    build_dim_customer(spark, df, (wh / "customer_history").resolve().as_posix(), customer, key)
    upsert_dim_service_profile(spark, df, (wh / "dim_service_profile").resolve().as_posix())
    write_fact_snapshot(spark, df, customer, (wh / "fact_customer_snapshot").resolve().as_posix(),
                        key, run_id)


MONTHLY, YEARLY = "Month-to-month", "One year"


def versions(spark, months):
    """months: {yyyymmdd: {customer: contract}} -> {customer: [(contract, valid_from, valid_to), ...]}"""
    rows = [(month, customer, "Female", False, True, False, contract)
            for month, customers in months.items() for customer, contract in customers.items()]
    history = spark.createDataFrame(rows, ["snapshot_date_key", "customer_id", *TRACKED])
    out = {}
    for r in customer_versions(history).orderBy("customer_id", "valid_from_date_key").collect():
        assert r["is_current"] == (r["valid_to_date_key"] == OPEN_DATE_KEY)
        out.setdefault(r["customer_id"], []).append((r["contract"], r["valid_from_date_key"], r["valid_to_date_key"]))
    return out


def test_customer_versions_follow_every_kind_of_change(spark):
    # "back" is away in month 2 and returns with the same contract; "again" changes and changes back.
    result = versions(spark, {
        20261001: {"same": MONTHLY, "moved": MONTHLY, "left": MONTHLY, "back": YEARLY, "again": MONTHLY},
        20261101: {"same": MONTHLY, "moved": YEARLY, "left": MONTHLY, "again": YEARLY},
        20261201: {"same": MONTHLY, "moved": YEARLY, "new": MONTHLY, "back": YEARLY, "again": MONTHLY},
    })
    assert result == {
        "same": [(MONTHLY, 20261001, OPEN_DATE_KEY)],
        "moved": [(MONTHLY, 20261001, 20261101), (YEARLY, 20261101, OPEN_DATE_KEY)],
        "left": [(MONTHLY, 20261001, 20261201)],
        "new": [(MONTHLY, 20261201, OPEN_DATE_KEY)],
        "back": [(YEARLY, 20261001, 20261101), (YEARLY, 20261201, OPEN_DATE_KEY)],
        "again": [(MONTHLY, 20261001, 20261101), (YEARLY, 20261101, 20261201), (MONTHLY, 20261201, OPEN_DATE_KEY)],
    }


def test_customer_versions_skip_months_that_were_never_loaded(spark):
    assert versions(spark, {20261001: {"a": MONTHLY}, 20270101: {"a": MONTHLY}}) == {
        "a": [(MONTHLY, 20261001, OPEN_DATE_KEY)]}


def contract_by_month(spark, wh):
    """The contract each fact row points to, which must be the one valid in the fact's own month."""
    fact, dim = table(spark, wh, "fact_customer_snapshot"), table(spark, wh, "dim_customer")
    rows = fact.join(dim.select("customer_key", "contract", "valid_from_date_key", "valid_to_date_key"), "customer_key").collect()
    assert len(rows) == fact.count()
    assert all(r["valid_from_date_key"] <= r["snapshot_date_key"] < r["valid_to_date_key"] for r in rows)
    return {(r["customer_id"], r["snapshot_date_key"]): r["contract"] for r in rows}


@pytest.mark.integration  # writes Delta / trains a model: slow on a laptop
def test_months_loaded_twice_late_or_corrected_give_the_same_history(spark, tmp_path):
    october = [silver_row("a"), silver_row("b")]
    november = [silver_row("a", contract=YEARLY), silver_row("b"), silver_row("c")]
    december = [silver_row("a", contract=YEARLY), silver_row("c")]
    expected = {("a", 20261001): MONTHLY, ("b", 20261001): MONTHLY, ("a", 20261101): YEARLY,
                ("b", 20261101): MONTHLY, ("c", 20261101): MONTHLY, ("a", 20261201): YEARLY, ("c", 20261201): MONTHLY}

    def dim(wh):
        return {tuple(r) for r in table(spark, wh, "dim_customer").collect()}

    ordered, late = tmp_path / "ordered", tmp_path / "late"
    for month, rows in [("2026-10", october), ("2026-11", november), ("2026-12", december), ("2026-11", november)]:
        build_month(spark, ordered, rows, month, "r")
    assert contract_by_month(spark, ordered) == expected

    # November arrives last, after a wrong October was corrected: same warehouse in the end
    for month, rows in [("2026-10", [silver_row("a", contract="Two year"), silver_row("x")]), ("2026-12", december),
                        ("2026-10", october), ("2026-11", november)]:
        build_month(spark, late, rows, month, "r")
    assert contract_by_month(spark, late) == expected
    assert dim(late) == dim(ordered)


@pytest.mark.integration  # writes Delta / trains a model: slow on a laptop
def test_a_warehouse_without_history_is_replaced_only_when_no_other_month_is_lost(spark, tmp_path):
    build_month(spark, tmp_path / "made", [silver_row("a")], "2026-10", "old")
    fact = table(spark, tmp_path / "made", "fact_customer_snapshot")

    def old_format(root, months):
        """The fact as it was before customer history: every column except customer_id."""
        (fact.drop("customer_id").withColumn("snapshot_date_key", F.explode(F.array(*[F.lit(m) for m in months])))
            .write.format("delta").partitionBy("snapshot_date_key")
            .save((root / "fact_customer_snapshot").resolve().as_posix()))

    silver = (tmp_path / "silver").resolve().as_posix()
    silver_df(spark, [silver_row("a")]).write.format("delta").save(silver)
    old_format(tmp_path / "one", [20261001])
    build_warehouse(spark, silver, tmp_path / "one", "2026-10", "new")
    rows = table(spark, tmp_path / "one", "fact_customer_snapshot").collect()
    assert [(r["customer_id"], r["run_id"]) for r in rows] == [("a", "new")]

    old_format(tmp_path / "two", [20260901, 20261001])
    with pytest.raises(ValueError, match="20260901"):
        build_warehouse(spark, silver, tmp_path / "two", "2026-10", "new")
    assert table(spark, tmp_path / "two", "fact_customer_snapshot").count() == 2


@pytest.mark.integration  # writes Delta / trains a model: slow on a laptop
def test_service_profile_key_deterministic_and_deduped(spark, tmp_path):
    wh = tmp_path / "wh"
    rows = [silver_row("a"), silver_row("b"), silver_row("c", contract="Two year")]
    build_month(spark, wh, rows, "2026-10", "r1")
    keys = {r["contract"]: r["service_profile_key"] for r in table(spark, wh, "dim_service_profile").collect()}
    assert set(keys) == {"Month-to-month", "Two year"}
    fact = {r["customer_id"]: r["service_profile_key"] for r in table(spark, wh, "fact_customer_snapshot").collect()}
    assert fact["a"] == fact["b"] == keys["Month-to-month"] and fact["c"] == keys["Two year"]

    # same input in a fresh warehouse gives the same keys; a second month adds no duplicates
    upsert_dim_service_profile(spark, silver_df(spark, rows), (tmp_path / "wh2" / "p").resolve().as_posix())
    again = {r["contract"]: r["service_profile_key"]
             for r in spark.read.format("delta").load((tmp_path / "wh2" / "p").resolve().as_posix()).collect()}
    assert again == keys
    upsert_dim_service_profile(spark, silver_df(spark, rows), (wh / "dim_service_profile").resolve().as_posix())
    assert table(spark, wh, "dim_service_profile").count() == 2


def test_dim_date_boundaries(spark):
    df = build_dim_date(spark)
    first, last = df.orderBy("full_date").first(), df.orderBy(F.col("full_date").desc()).first()
    assert (first["date_key"], str(first["full_date"])) == (20200101, "2020-01-01")
    assert (last["date_key"], str(last["full_date"])) == (20301231, "2030-12-31")
    assert df.count() == 4018 and df.select("date_key").distinct().count() == 4018
    row = df.filter("date_key = 20261001").first()
    assert (row["year"], row["quarter"], row["month"]) == (2026, 4, 10)
    assert (row["month_name"], row["year_month"], row["is_month_start"]) == ("October", "2026-10", True)
    assert month_key("2026-10") == 20261001


@pytest.mark.integration  # writes Delta / trains a model: slow on a laptop
def test_snapshot_replace_where_is_idempotent_per_month(spark, tmp_path):
    wh = tmp_path / "wh"
    build_month(spark, wh, [silver_row("a"), silver_row("b")], "2026-10", "A1")
    build_month(spark, wh, [silver_row("a"), silver_row("b"), silver_row("c")], "2026-11", "B1")
    build_month(spark, wh, [silver_row("a", churn_flag=1), silver_row("b")], "2026-10", "A2")

    fact = table(spark, wh, "fact_customer_snapshot")
    by_month = {r["snapshot_date_key"]: r["n"] for r in fact.groupBy("snapshot_date_key").agg(
        F.count("*").alias("n")).collect()}
    assert by_month == {20261001: 2, 20261101: 3}
    assert {r["run_id"] for r in fact.filter("snapshot_date_key = 20261001").collect()} == {"A2"}
    assert {r["run_id"] for r in fact.filter("snapshot_date_key = 20261101").collect()} == {"B1"}
    assert fact.filter("snapshot_date_key = 20261001").agg(F.sum("churn_flag")).first()[0] == 1


def test_jdbc_url_integrated(monkeypatch):
    monkeypatch.setenv("SQLSERVER_AUTH", "integrated")
    monkeypatch.setenv("SQLSERVER_HOST", "h")
    monkeypatch.setenv("SQLSERVER_PORT", "1500")
    url = jdbc_url("db1")
    assert url.startswith("jdbc:sqlserver://h:1500;databaseName=db1;")
    assert "integratedSecurity=true" in url
    assert "password" not in url.lower()
    assert jdbc_options() == {"driver": "com.microsoft.sqlserver.jdbc.SQLServerDriver"}


def test_jdbc_sql_auth(monkeypatch, caplog):
    monkeypatch.setenv("SQLSERVER_AUTH", "sql")
    monkeypatch.delenv("SQLSERVER_PASSWORD", raising=False)
    monkeypatch.setenv("SQLSERVER_USER", "u")
    with pytest.raises(ValueError, match="SQLSERVER_PASSWORD"):
        jdbc_url("db1")
    with pytest.raises(ValueError):
        jdbc_options()

    monkeypatch.setenv("SQLSERVER_PASSWORD", "s3cret-pw")
    with caplog.at_level(logging.DEBUG):
        url = jdbc_url("db1")
    assert "integratedSecurity" not in url and "s3cret-pw" not in url
    assert jdbc_options()["password"] == "s3cret-pw"
    assert "s3cret-pw" not in caplog.text


def test_split_batches():
    text = "SELECT 1;\nGO\n\n  go  \nSELECT 2;\nSELECT 3;\r\nGO\nSELECT 'GO now';\n"
    assert split_batches(text) == ["SELECT 1;", "SELECT 2;\nSELECT 3;", "SELECT 'GO now';"]


# ---- integration: real SQL Server (separate test database) ----

def sqlserver_up():
    try:
        with socket.create_connection(("localhost", 1433), timeout=2):
            return True
    except OSError:
        return False


TEST_DB = "churn_db_test"


@pytest.fixture(scope="module")
def test_database(spark):
    run_ddl(spark, TEST_DB)
    yield TEST_DB
    drop_database(spark, TEST_DB)


@pytest.mark.integration
@pytest.mark.skipif(not RAW_CSV.exists(), reason="raw CSV missing")
@pytest.mark.skipif(not sqlserver_up(), reason="SQL Server not reachable on localhost:1433")
def test_load_and_reconcile_against_sql_server(spark, tmp_path, test_database):
    wh = tmp_path / "wh"
    build_warehouse(spark, SILVER_PATH, wh, "2026-10", "itest")
    loaded, results = load_and_check(
        spark, warehouse_dir=wh, gold_dir=GOLD_DIR, silver_path=SILVER_PATH,
        dq_results_path=DQ_RESULTS_PATH, recon_results_path=tmp_path / "recon",
        snapshot_month="2026-10", database=test_database, run_id="itest",
        report_json=tmp_path / "sqlserver_report.json", evidence_dir=tmp_path / "evidence",
    )
    assert "fact_retention_action" not in loaded
    ids = {r["check_id"] for r in results}
    assert {"rc13.fact_customer", "rc13.fact_service", "rc13.dim_date", "rc14"} <= ids
    assert any(i.startswith("rc09.") for i in ids) and any(i.startswith("rc10.") for i in ids)
    assert all(r["status"] == "pass" for r in results), [r for r in results if r["status"] != "pass"]
    assert (tmp_path / "evidence" / "sqlserver_load.json").exists()
