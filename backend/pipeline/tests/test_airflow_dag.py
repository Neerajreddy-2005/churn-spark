"""Checks on the Airflow workflow that need neither Airflow nor Spark; it is run for real in Docker."""
import ast
import os
import subprocess
import sys

from src.config.settings import PROJECT_ROOT
from src.evidence.monthly_data import month_names
from src.pipeline import STAGES

TREE = ast.parse((PROJECT_ROOT / "airflow" / "dags" / "churn_monthly.py").read_text(encoding="utf-8"))
CONSTANTS = {n.targets[0].id: ast.literal_eval(n.value) for n in TREE.body
             if isinstance(n, ast.Assign) and n.targets[0].id in ("FIRST_MONTH", "STAGES", "CHECKS")}


def test_workflow_runs_every_stage_in_pipeline_order_except_sql_server():
    assert CONSTANTS["STAGES"] == [s for s in STAGES if s != "sqlserver"]
    assert CONSTANTS["CHECKS"] < set(STAGES)


def test_every_month_uses_the_model_of_the_first_one(tmp_path):
    env = {**os.environ, "CHURN_DATA_ROOT": str(tmp_path / "2026-08"), "CHURN_MODEL_DIR": str(tmp_path / "model")}
    out = subprocess.run([sys.executable, "-c", "from src.config import settings as s; print(s.MODEL_DIR)"],
                         cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, check=True).stdout.strip()
    assert out == str(tmp_path / "model")


def test_workflow_dates_match_the_generated_months():
    dag = next(n for n in ast.walk(TREE) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "DAG")
    dates = {k.arg: "{}-{:02d}".format(*[a.value for a in k.value.args[:2]])
             for k in dag.keywords if k.arg in ("start_date", "end_date")}
    months = month_names(CONSTANTS["FIRST_MONTH"])
    assert dates == {"start_date": months[0], "end_date": months[-1]}


def test_months_share_a_warehouse_but_not_their_working_tables(tmp_path):
    env = {**os.environ, "CHURN_DATA_ROOT": str(tmp_path / "2026-08"), "CHURN_WAREHOUSE_DIR": str(tmp_path / "warehouse")}
    out = subprocess.run([sys.executable, "-c", "from src.config import settings as s; print(s.SILVER_PATH); print(s.WAREHOUSE_DIR)"],
                         cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, check=True).stdout.splitlines()
    assert out == [str(tmp_path / "2026-08" / "silver" / "telco_customers"), str(tmp_path / "warehouse")]
