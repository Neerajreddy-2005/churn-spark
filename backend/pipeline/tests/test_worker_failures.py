"""What the worker saves, and what it leaves alone, when an upload goes wrong. Supabase and Spark are
replaced by recorders, so these paths are checked on every push and not only against the live project."""
import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from src.generic.train import TrainingError
from src.integration import dataset_worker as dw
from src.integration import supabase_worker as w
from src.ingestion.bronze_loader import ColumnMismatch
from src.model.train import META_FILE
from src.quality.runner import DataQualityError
from src.reconciliation.checks import ReconciliationError
from tests.test_generic_profile import bank_like, review_of

ORG = "11111111-2222-4333-8444-555555555555"
UPLOAD = {"id": "22222222-2222-4333-8444-555555555555", "org_id": ORG, "file_path": f"{ORG}/f.csv",
          "size_bytes": "8", "snapshot_month": "2026-01", "original_name": "f.csv", "uploaded_by": None}


def never(*args, **kwargs):
    raise AssertionError("this step must not run")


@pytest.fixture
def saved(tmp_path, monkeypatch):
    """Everything the worker would have written to Supabase."""
    log = SimpleNamespace(sql=[], tables=[], runs=[], final=[])
    model = tmp_path / "model"
    model.mkdir()
    (model / META_FILE).write_text("{}", encoding="utf-8")
    monkeypatch.setattr(w, "MODEL_DIR", model)
    monkeypatch.setattr(w, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(w, "UPLOADS_DIR", tmp_path / "uploads")
    monkeypatch.setattr(w, "WORKER_EVIDENCE", tmp_path / "worker_runs.jsonl")
    monkeypatch.setattr(w, "download", lambda upload, dest_dir: dest_dir / "input.csv")
    monkeypatch.setattr(w, "record_run", lambda conn, run, org_id, upload: log.runs.append(run))
    monkeypatch.setattr(w, "set_final_status",
                        lambda conn, upload_id, status, reason, run_id: log.final.append((status, reason, run_id)))
    monkeypatch.setattr(dw, "load_dataset", lambda conn, upload_id: None)
    monkeypatch.setattr(dw, "route", lambda path: "telco")
    for module in (w, dw):
        monkeypatch.setattr(module, "_db", lambda spark: nullcontext(None))
        monkeypatch.setattr(module, "execute", lambda conn, sql, params=(): log.sql.append((sql, params)))
        monkeypatch.setattr(module, "_jdbc_write", lambda df, table: log.tables.append(table))
        monkeypatch.setattr(module, "write_check_results",
                            lambda spark, results, schema, table, org_id: log.tables.append(table))
    return log


def checking_stage(results, error=None):
    """A stand-in for run_dq / run_reconciliation: writes the report first, then raises, like the real ones."""
    def run(spark, *, report_json, **paths):
        report_json.parent.mkdir(parents=True, exist_ok=True)
        report_json.write_text(json.dumps({"results": results}), encoding="utf-8")
        if error:
            raise error
    return run


# ---- Telco uploads ----

def test_wrong_columns_are_rejected_with_the_reason(saved, monkeypatch):
    def wrong_columns(*args, **kwargs):
        raise ColumnMismatch(["tenure"], ["Tenure"])
    monkeypatch.setattr(w, "load_bronze", wrong_columns)
    monkeypatch.setattr(w, "run_dq", never)
    assert w.process_upload(None, UPLOAD)["status"] == "rejected"
    [(status, reason, run_id)] = saved.final
    assert status == "rejected" and "Missing columns: tenure" in reason and "case-sensitive" in reason
    assert run_id is None and not saved.runs  # nothing was loaded, so there is no run to link to


def test_failed_quality_saves_the_checks_and_stops(saved, monkeypatch):
    bad = {"rule_id": "dq03", "description": "customerID is unique", "status": "fail", "failing_rows": 2}
    monkeypatch.setattr(w, "load_bronze", lambda *args, **kwargs: 10)
    monkeypatch.setattr(w, "run_dq", checking_stage([bad], DataQualityError("dq03")))
    monkeypatch.setattr(w, "write_silver", never)
    result = w.process_upload(None, UPLOAD)
    assert result["status"] == "rejected" and "dq03 customerID is unique (2 rows)" in result["status_reason"]
    assert saved.tables == ["dq_results"] and not saved.sql  # the month's earlier scores are untouched
    assert saved.runs[0]["dq_summary"] == {"pass": 0, "warn": 0, "fail": 1}
    assert saved.final[0][2] == result["run_id"]


def test_failed_reconciliation_never_replaces_the_scores(saved, monkeypatch):
    monkeypatch.setattr(w, "load_bronze", lambda *args, **kwargs: 10)
    monkeypatch.setattr(w, "run_dq", checking_stage([{"status": "pass"}]))
    monkeypatch.setattr(w, "write_silver", lambda *args, **kwargs: 9)
    monkeypatch.setattr(w, "write_gold", lambda *args, **kwargs: {"gold_overall": 1})
    monkeypatch.setattr(w, "run_reconciliation", checking_stage(
        [{"status": "fail"}], ReconciliationError("Reconciliation failed: rc02")))
    monkeypatch.setattr(w, "score_table", never)
    result = w.process_upload(None, UPLOAD)
    assert (result["status"], result["status_reason"]) == ("failed", "Reconciliation failed: rc02")
    assert saved.tables == ["dq_results", "reconciliation_results"] and not saved.sql


def test_missing_model_fails_without_showing_paths(saved, monkeypatch, tmp_path):
    monkeypatch.setattr(w, "MODEL_DIR", tmp_path / "no-model")
    monkeypatch.setattr(w, "download", never)
    result = w.process_upload(None, UPLOAD)
    assert result["status"] == "failed" and "models/" not in result["status_reason"]
    assert result["run_id"][:8] in result["status_reason"]


def test_a_lost_database_does_not_stop_the_worker(saved, monkeypatch):
    def lost(*args):
        raise RuntimeError("connection closed")
    monkeypatch.setattr(w, "run_pipeline", lambda *args: None)
    monkeypatch.setattr(w, "set_final_status", lost)
    result = w.process_upload(None, UPLOAD)
    assert result["status"] == "failed" and "connection closed" not in result["status_reason"]


@pytest.mark.parametrize("answer, error", [
    ((404, {"message": "not found"}), RuntimeError),
    ((500, b"error page"), RuntimeError),
    ((200, b"x" * (w.MAX_BYTES + 1)), w.Rejected),  # the size in the uploads row can be a lie
])
def test_download_refuses_missing_and_oversized_files(monkeypatch, tmp_path, answer, error):
    monkeypatch.setattr(w, "service_key", lambda: "key")
    monkeypatch.setattr(w.api, "storage_download_bytes", lambda *args: answer)
    with pytest.raises(error):
        w.download(UPLOAD, tmp_path)
    assert not list(tmp_path.iterdir())


def test_download_keeps_the_exact_bytes(monkeypatch, tmp_path):
    monkeypatch.setattr(w, "service_key", lambda: "key")
    monkeypatch.setattr(w.api, "storage_download_bytes", lambda *args: (200, b"\xff\r\n\x00"))
    path = w.download({**UPLOAD, "file_path": f"{ORG}/f.XLSX"}, tmp_path / "new")
    assert path.name == "input.xlsx" and path.read_bytes() == b"\xff\r\n\x00"


class FakeConnection:
    def __init__(self):
        self.calls = []

    def setAutoCommit(self, on):
        self.calls.append(f"autocommit {on}")

    def commit(self):
        self.calls.append("commit")

    def rollback(self):
        self.calls.append("rollback")


@pytest.mark.parametrize("insert_fails, ending", [(False, "commit"), (True, "rollback")])
def test_segment_totals_are_replaced_completely_or_not_at_all(monkeypatch, insert_fails, ending):
    def execute(conn, sql, params):
        conn.calls.append(sql.split()[0])
        if insert_fails and sql.startswith("insert"):
            raise RuntimeError("insert failed")
    monkeypatch.setattr(w, "execute", execute)
    conn = FakeConnection()
    row = dict.fromkeys(("org_id", "snapshot_month", "segment_type", "segment", "customers", "churned",
                         "churn_rate_pct", "mrr", "mrr_lost"))
    with pytest.raises(RuntimeError) if insert_fails else nullcontext():
        w.replace_segment_aggregates(conn, ORG, "2026-01", [row])
    assert conn.calls == ["autocommit False", "delete", "insert", ending, "autocommit True"]


@pytest.mark.parametrize("limit, processed", [(None, ["a", "b", "c"]), (2, ["a", "b"])])
def test_queue_runs_until_empty_or_the_limit(monkeypatch, limit, processed):
    waiting = [{"id": i, "snapshot_month": "2026-01"} for i in "abc"]
    released = []
    monkeypatch.setattr(w, "_db", lambda spark: nullcontext(None))
    monkeypatch.setattr(w, "fail_stuck", lambda conn, org_id: released.append(org_id))
    monkeypatch.setattr(w, "claim_next", lambda conn, org_id: waiting.pop(0) if waiting else None)
    monkeypatch.setattr(w, "process_upload", lambda spark, upload: upload["id"])
    assert w.process_queue(None, ORG, limit) == processed
    assert released == [ORG]


# ---- other churn files (mode 2) ----

@pytest.mark.parametrize("telco_columns, kind", [(20, "telco"), (15, "telco"), (14, "generic")])
def test_near_telco_files_go_to_the_telco_checks(monkeypatch, tmp_path, telco_columns, kind):
    header = [*dw.REQUIRED_RAW_COLUMNS[:telco_columns], "other"]
    monkeypatch.setattr(dw, "_read", lambda path: (header, [], {}))
    assert dw.route(tmp_path / "f.csv") == kind
    assert dw.route(tmp_path / "f.xlsx") == "generic"


def new_run():
    return {"run_id": "r1", "stage_seconds": {}, "rows": {}, "status": "done"}


def test_unclear_file_waits_for_a_person_and_hides_personal_values(saved, monkeypatch, tmp_path):
    profile = bank_like(rows=150)  # too few rows to train without asking
    profile["columns"][2]["top"] = [("Smith", 3)]
    monkeypatch.setattr(dw, "_read", lambda path: ([], [], {"rows": 150}))
    monkeypatch.setattr(dw, "write_canonical", lambda *args: [])
    monkeypatch.setattr(dw, "profile_table", lambda *args: profile)
    monkeypatch.setattr(dw, "train_phase", never)
    run = new_run()
    dw.profile_phase(None, UPLOAD, tmp_path / "f.csv", run, tmp_path)
    assert run["status"] == "needs_review"
    [(sql, params)] = saved.sql
    assert "insert into public.datasets" in sql and "Smith" not in str(params) and "Surname" in str(params)


@pytest.fixture
def training(saved, monkeypatch, tmp_path):
    """train_phase on a good file and review; a test changes the one thing that goes wrong."""
    profile = bank_like()
    scores = SimpleNamespace(released=False)
    scores.select = lambda *columns: SimpleNamespace(coalesce=lambda n: None)
    scores.unpersist = lambda: setattr(scores, "released", True)
    result = {"rows": {"total": 1000}, "reconciled": True, "reconciliation": [
        {"check_id": "g-rc1", "description": "rows", "expected": "1000", "actual": "1000", "status": "pass"}]}
    monkeypatch.setattr(dw, "_read", lambda path: ([c["name"] for c in profile["columns"]], [], {}))
    monkeypatch.setattr(dw, "write_canonical", lambda *args: [])
    monkeypatch.setattr(dw, "train_dataset", lambda *args: (result, scores))
    monkeypatch.setattr(dw, "F", SimpleNamespace(lit=lambda value: SimpleNamespace(alias=lambda name: name)))

    def start(review):
        dw.train_phase(None, UPLOAD, tmp_path / "f.csv", new_run(), tmp_path,
                       {"profile": profile, "review": review})
    return SimpleNamespace(start=start, review=review_of(profile), result=result, scores=scores)


def test_scores_are_saved_when_everything_agrees(saved, training):
    training.start(training.review)
    assert saved.tables == ["dq_results", "reconciliation_results", "dataset_scores"]
    assert any("delete from public.dataset_scores" in sql for sql, _ in saved.sql)  # a retry never doubles rows
    assert training.scores.released


@pytest.mark.parametrize("change, message", [
    (None, "waiting for its columns"),
    ({"target": "c99"}, "not in this file"),
    ({"positive": "maybe"}, "Data checks failed: g03"),
])
def test_bad_reviews_never_reach_training(saved, training, monkeypatch, change, message):
    monkeypatch.setattr(dw, "train_dataset", never)
    with pytest.raises(w.Rejected, match=message):
        training.start(change and {**training.review, **change})
    assert "dataset_scores" not in saved.tables


def test_exploring_only_trains_nothing(saved, training, monkeypatch):
    monkeypatch.setattr(dw, "train_dataset", never)
    training.start({"explore_only": True})
    assert not saved.tables and '{"explore_only": true}' in saved.sql[0][1]


def test_a_file_that_changed_after_its_review_is_rejected(training, monkeypatch):
    monkeypatch.setattr(dw, "_read", lambda path: (["something", "else"], [], {}))
    monkeypatch.setattr(dw, "train_dataset", never)
    with pytest.raises(w.Rejected, match="no longer matches"):
        training.start(training.review)


def test_training_problem_reaches_the_user(training, monkeypatch):
    def too_few(*args):
        raise TrainingError("Too few customers left.")
    monkeypatch.setattr(dw, "train_dataset", too_few)
    with pytest.raises(w.Rejected, match="Too few customers left."):
        training.start(training.review)


def test_scores_that_do_not_reconcile_are_not_saved(saved, training):
    training.result["reconciled"] = False
    training.result["reconciliation"][0]["status"] = "fail"
    with pytest.raises(w.Rejected, match="Reconciliation failed: g-rc1"):
        training.start(training.review)
    assert "dataset_scores" not in saved.tables and training.scores.released
    assert not any("delete" in sql for sql, _ in saved.sql)
