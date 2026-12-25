"""One run per month: file -> bronze -> dq -> silver -> gold -> reconcile -> warehouse -> train -> score.

Each task is one stage of src/pipeline.py in its own process, so a failed stage is retried alone.
Every month has its own data folder: retrying an old month can't pick up a newer month's tables.
Only the warehouse (customer history) is shared, and it accepts months in any order.

July 2026 stands for the real IBM file, which has no date; the later months are SYNTHETIC
(src/evidence/monthly_data.py). SQL Server is left out: it needs the laptop's Windows sign-in.
"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from airflow.providers.standard.operators.bash import BashOperator
from airflow.sdk import DAG

FIRST_MONTH = "2026-07"
STAGES = ["bronze", "dq", "silver", "gold", "reconcile", "warehouse", "train", "score"]
# A failed check fails again on the same data, so these stop the month at once and wait for a person.
CHECKS = {"dq", "reconcile"}
MONTH = "{{ logical_date.strftime('%Y-%m') }}"
ALERTS = Path("/churn-data/alerts.jsonl")
PYTHON = "cd /opt/churn && /opt/pipeline/bin/python -m"


def alert(context):
    """Called once a task has failed for good (after its retries)."""
    ti = context["ti"]
    line = {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "month": f"{context['logical_date']:%Y-%m}",
            "task": ti.task_id, "attempt": ti.try_number, "error": str(context.get("exception"))[:300]}
    # shortcut: a local file, fine for one person looking at it; send email or chat when others depend on the run
    with ALERTS.open("a", encoding="utf-8") as f:
        f.write(json.dumps(line) + "\n")


with DAG(
    "churn_monthly",
    schedule="@monthly",
    start_date=datetime(2026, 7, 1),
    end_date=datetime(2026, 12, 1),  # the last month monthly_data.py makes
    catchup=False,  # load the months with: airflow backfill create
    max_active_runs=1,  # all months write the same warehouse
    default_args={
        "retries": 2,
        "retry_delay": timedelta(seconds=30),
        "execution_timeout": timedelta(minutes=15),
        "on_failure_callback": alert,
        "append_env": True,
        "env": {"CHURN_DATA_ROOT": f"/churn-data/{MONTH}", "CHURN_WAREHOUSE_DIR": "/churn-data/warehouse"},
    },
    doc_md=__doc__,
) as dag:
    previous = BashOperator(
        task_id="month_file",
        bash_command=(
            'mkdir -p "$CHURN_DATA_ROOT/raw" && made=$(mktemp -d) && '
            f"(export CHURN_DATA_ROOT=/source; {PYTHON} src.evidence.monthly_data --first {FIRST_MONTH} --out $made) && "
            f'cp "$made/{MONTH}.csv" "$CHURN_DATA_ROOT/raw/Telco-Customer-Churn.csv"'
        ),
    )
    for stage in STAGES:
        synthetic = f"{{{{ '' if logical_date.strftime('%Y-%m') == '{FIRST_MONTH}' else '--synthetic' }}}}"
        task = BashOperator(
            task_id=stage,
            bash_command=f"{PYTHON} src.pipeline --stage {stage} --snapshot-month {MONTH} {synthetic}",
            retries=0 if stage in CHECKS else 2,
        )
        previous >> task
        previous = task
