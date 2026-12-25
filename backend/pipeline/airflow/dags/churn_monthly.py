"""One run per month: file -> bronze -> dq -> silver -> gold -> reconcile -> warehouse -> train -> score -> monitor.

Each task is one stage of src/pipeline.py in its own process, so a failed stage is retried alone.
Every month has its own data folder: retrying an old month can't pick up a newer month's tables.
The warehouse (customer history) is shared and accepts months in any order. The model is shared too: only
the first month trains it. Every later month is scored with that same model and then compared with its
training data (src/model/monitor.py); a person decides when to train again.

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


def write_alert(context, **details):
    ti = context["ti"]
    line = {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "month": f"{context['logical_date']:%Y-%m}",
            "task": ti.task_id, "attempt": ti.try_number, **details}
    # shortcut: a local file, fine for one person looking at it; send email or chat when others depend on the run
    with ALERTS.open("a", encoding="utf-8") as f:
        f.write(json.dumps(line) + "\n")


def alert(context):
    """Called once a task has failed for good (after its retries)."""
    write_alert(context, error=str(context.get("exception"))[:300])


def drift_alert(context):
    """Drift doesn't fail the month: the scores are written, and a person gets the warning."""
    report = json.loads(Path(f"/churn-data/{context['logical_date']:%Y-%m}/evidence/model_monitoring.json").read_text(encoding="utf-8"))
    if report["status"] != "ok":
        write_alert(context, status=report["status"], reasons=report["reasons"])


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
        "env": {"CHURN_DATA_ROOT": f"/churn-data/{MONTH}", "CHURN_WAREHOUSE_DIR": "/churn-data/warehouse",
                "CHURN_MODEL_DIR": "/churn-data/model"},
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
    first_month = f"logical_date.strftime('%Y-%m') == '{FIRST_MONTH}'"
    for stage in STAGES:
        synthetic = f"{{{{ '' if {first_month} else '--synthetic' }}}}"
        task = BashOperator(
            task_id=stage,
            # Exit code 99 marks the task as skipped: later months keep the model of the first one.
            bash_command=(f"{{{{ '' if {first_month} else 'exit 99; ' }}}}" if stage == "train" else "")
            + f"{PYTHON} src.pipeline --stage {stage} --snapshot-month {MONTH} {synthetic}",
            retries=0 if stage in CHECKS else 2,
            trigger_rule="none_failed" if stage == "score" else "all_success",
        )
        previous >> task
        previous = task
    previous >> BashOperator(
        task_id="monitor",
        bash_command=f"{PYTHON} src.model.monitor --snapshot-month {MONTH}",
        on_success_callback=drift_alert,
    )
