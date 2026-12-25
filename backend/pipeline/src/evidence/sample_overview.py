"""Save one month's Overview numbers for the website's public sample page, which must work without Supabase.

Reads the local results of the last full run (public IBM file) and builds the rows with the upload worker's own
function, so the sample shows what the live page would. Run again after a new full run, from backend/pipeline:
    python -m src.evidence.sample_overview
"""
import json

from pyspark.sql import functions as F

from src.config.settings import (EVIDENCE_DIR, GOLD_DIR, GOLD_OVERALL, GOLD_SEGMENTS, MODEL_SCORES_PATH, REPO_ROOT,
                                 SILVER_PATH)
from src.config.storage import read_delta
from src.ingestion.spark_session import get_spark
from src.integration.supabase_worker import segment_aggregate_rows

OUT = REPO_ROOT / "frontend" / "src" / "sample-overview.json"
TOP = 6  # as many as the Overview page lists


def build(spark, run):
    month = run["snapshot_month"]
    results = {s["stage"]: s["result"] for s in run["stages"]}
    gold = {t: read_delta(spark, GOLD_DIR / t) for t in (GOLD_OVERALL, *GOLD_SEGMENTS)}
    segments = segment_aggregate_rows(read_delta(spark, SILVER_PATH), gold, None, month)
    for row in segments:
        del row["org_id"]
        row |= {k: None if row[k] is None else float(row[k]) for k in ("churn_rate_pct", "mrr", "mrr_lost")}
    scores = read_delta(spark, MODEL_SCORES_PATH)
    bands = {r["risk_band"]: r["count"] for r in scores.groupBy("risk_band").count().collect()}
    top = (scores.orderBy(F.desc("risk_score"), "customer_id").limit(TOP)
           .select("customer_id", "risk_score", "risk_band", "reason_1").collect())
    # The three sources must describe the same run, or the page would mix two of them.
    if bands != results["score"]["band_counts"] or segments[0]["customers"] != results["bronze"]["rows"]:
        raise SystemExit("Local tables don't match pipeline_run.json: run the full pipeline first.")
    return {
        "segments": segments, "bands": bands,
        "top": [r.asDict() | {"snapshot_month": month} for r in top],
        "run": {"run_id": run["run_id"], "finished_at": run["finished"],
                "dq_summary": results["dq"], "recon_summary": results["reconcile"]},
    }


if __name__ == "__main__":
    session = get_spark()
    try:
        sample = build(session, json.loads((EVIDENCE_DIR / "pipeline_run.json").read_text(encoding="utf-8")))
    finally:
        session.stop()
    OUT.write_text(json.dumps(sample, indent=1, default=float) + "\n", encoding="utf-8", newline="\n")
    print(f"{OUT.name}: {len(sample['segments'])} segments, {sample['bands']}, run {sample['run']['run_id'][:8]}")
