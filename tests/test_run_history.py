"""Offline tests for durable CADPlan reservations and read-only recovery."""

from concurrent.futures import ThreadPoolExecutor
import gc
import json
import multiprocessing
import os
import sqlite3
import threading

import pytest

from src.cad_database import CADDatabase
from src.cad_understanding.common import ensure_understanding_schema
from src.cad_understanding.run_history import PlanRun, RunConflict, get_cad_plan_run
from src.cad_understanding.workflow import compile_cad_workflow
from src.operation_result import OperationText
from src.scan_state import ScanPage


@pytest.fixture
def db(tmp_path):
    database = CADDatabase(str(tmp_path / "runs.db"))
    database.configure_context(workspace_id="w", conversation_id="c", thread_id="t", drawing_name="a.dwg")
    return database


def plan(count=1):
    return {
        "plan_id": "demo",
        "description": "PRIVATE_DESCRIPTION",
        "steps": [
            {"op": "draw_text", "save_as": f"$t{i}", "args": {"text": "PRIVATE_CONTENT", "x": i, "y": 0}}
            for i in range(count)
        ],
    }


def inspect(db, **kwargs):
    result = get_cad_plan_run(database=db, **kwargs)
    assert result["ok"], result
    return result["data"]


def complete_step(run, spec, i=0):
    run.before_step(i, {**spec["steps"][i], "step_id": f"step_{i + 1}"})
    run.after_step(i, {"handles": [f"A{i}"], "source_handles": ["A"], "saved_value": "PRIVATE_OUTPUT"})


def test_empty_history_read_never_creates_journal(db):
    assert not get_cad_plan_run(database=db)["ok"]
    with db._conn() as conn:
        assert not db._table_exists(conn, "cad_plan_runs")


def test_run_pages_are_durable_and_redacted(db):
    spec = plan(3)
    run = PlanRun.start(db, spec, "样例-01", options={"private": "PRIVATE_OPTION"})
    assert inspect(db, run_id=run.run_id)["run"]["status"] == "pending"
    for i in range(3):
        complete_step(run, spec, i)
    db.upsert_entities_batch([], scan=ScanPage(0, 0, 0, 0, {}, "replace"))
    scan = db.get_scan_state()
    run.finish(
        {
            "ok": True,
            "message": "PRIVATE_MESSAGE",
            "data": {
                "args": {"text": "PRIVATE_ARGUMENT"},
                "validation_summary": {"checks": [{}]},
                "after_artifacts": {"rescan": OperationText("PRIVATE_SCAN", scan=scan)},
            },
        }
    )
    first = inspect(db, request_id="样例-01", limit=2)
    assert first["run"]["status"] == "completed"
    assert first["run"]["step_count"] == first["run"]["completed_steps"] == 3
    assert not first["run"]["replay_allowed"] and not first["run"]["needs_rescan"]
    assert first["run"]["evidence"]["validation_checks"] == 1
    assert first["next_offset"] == 2
    assert [step["step_id"] for step in first["steps"]] == ["step_1", "step_2"]
    assert first["steps"][1]["save_as"] == "$t1"
    assert first["steps"][1]["outputs"]["handles"] == ["A1"]
    assert first["steps"][1]["outputs"]["source_handles"] == ["A"]
    last = inspect(db, offset=2, limit=2)
    assert last["next_offset"] is None and len(last["steps"]) == 1
    assert not inspect(db, offset=10)["steps"]
    with db._conn() as conn:
        dump = "\n".join(conn.iterdump())
    assert "PRIVATE_" not in dump
    assert "request_digest" not in json.dumps(first) and "drawing_revision" not in json.dumps(first)
    # A new scan or a cleared interpretation cache must not authorize another dispatch.
    db.clear_entities(clear_understanding=True)
    assert inspect(db)["run"]["needs_rescan"]
    with pytest.raises(RunConflict) as exc:
        PlanRun.start(db, spec, "样例-01", options={"private": "PRIVATE_OPTION"})
    assert exc.value.code == "duplicate_request" and exc.value.run_id == run.run_id


def test_interrupted_run_is_evidence_only_after_reopening(db):
    spec = plan(3)
    run = PlanRun.start(db, spec, "not-replayable")
    complete_step(run, spec)
    run.before_step(1, spec["steps"][1])
    assert inspect(db)["run"]["status"] == "in_progress"
    identifier = run.run_id
    del run
    gc.collect()
    reopened = CADDatabase(db.db_path)
    reopened.configure_context(workspace_id="w", conversation_id="c", thread_id="t", drawing_name="active")
    missing = get_cad_plan_run(database=reopened, request_id="not-replayable")
    assert not missing["ok"] and missing["data"] == {"error_code": "run_not_found"}
    assert missing["next_tools"] == ["get_document_info"]
    assert identifier not in str(missing)
    reopened.configure_context(workspace_id="w", conversation_id="c", thread_id="t", drawing_name="a.dwg")
    data = inspect(reopened, run_id=identifier)
    assert data["run"]["status"] == "interrupted"
    assert data["run"]["pending_step"] == 1 and data["run"]["completed_steps"] == 1
    assert data["run"]["needs_rescan"] and not data["run"]["replay_allowed"]
    assert [item["status"] for item in data["steps"]] == ["read_back", "unconfirmed", "not_started"]
    with pytest.raises(RunConflict) as exc:
        PlanRun.start(reopened, spec, "not-replayable")
    assert exc.value.run_id == identifier


def _exit_after_intent(db_path, spec):
    """Simulate a host exiting during the native call, without Python cleanup."""
    db = CADDatabase(db_path)
    db.configure_context(workspace_id="w", conversation_id="c", thread_id="t", drawing_name="a.dwg")
    run = PlanRun.start(db, spec, "hard-stop")
    run.before_step(0, spec["steps"][0])
    os._exit(17)


def test_intent_survives_abrupt_process_exit(db):
    ring = {"kind": "ring", "center": [0, 0], "layer": "0", "outer_diameter": 20, "bore_diameter": 8}
    target = {**ring, "bore_diameter": 10}

    def publish(bore_radius):
        rows = [
            {
                "handle": handle,
                "type": "AcDbCircle",
                "layer": "0",
                "geometry": {"center": [0, 0, 0], "normal": [0, 0, 1], "radius": radius},
            }
            for handle, radius in (("A1", 10), ("A2", bore_radius))
        ]
        db.upsert_entities_batch(rows, scan=ScanPage(2, 0, 2, 2, {}, "replace"))

    publish(4)
    baseline = compile_cad_workflow(ring, database=db)["data"]
    assert baseline["status"] == "satisfied"
    refs = {key: baseline[key] for key in ("bindings", "binding_id")}
    edit = compile_cad_workflow(target, database=db, **refs)["data"]["plan"]
    assert len(edit["steps"]) == 1
    child = multiprocessing.get_context("spawn").Process(target=_exit_after_intent, args=(db.db_path, edit))
    child.start()
    try:
        child.join(timeout=20)
        assert child.exitcode == 17
    finally:
        if child.is_alive():
            child.terminate()
            child.join()
        child.close()
    observed = inspect(db, request_id="hard-stop")
    assert observed["run"]["status"] == "interrupted"
    assert observed["run"]["pending_step"] == 0 and observed["steps"][0]["status"] == "unconfirmed"
    # Even the first native call might have taken effect without returning.
    # Do not declare the old design satisfied or propose the same resize again.
    assert db.get_scan_state()["stale"]
    assert compile_cad_workflow(ring, database=db)["data"]["status"] == "blocked"
    assert compile_cad_workflow(target, database=db, **refs)["data"]["status"] == "blocked"
    publish(5)
    assert compile_cad_workflow(target, database=db, **refs)["data"]["status"] == "satisfied"
    with pytest.raises(RunConflict) as conflict:
        PlanRun.start(db, edit, "hard-stop")
    assert conflict.value.code == "duplicate_request"


def test_each_write_intent_invalidates_only_its_preceding_scan(db):
    spec = plan(2)
    page = ScanPage(0, 0, 0, 0, {}, "replace")
    db.upsert_entities_batch([], scan=page)
    scan = db.get_scan_state()
    run = PlanRun.start(db, spec, "step-checks")
    assert db.get_scan_state() == scan
    for index, step in enumerate(spec["steps"]):
        run.before_step(index, step)
        assert db.get_scan_state()["stale"]
        # Per-step verification publishes a new scan before the step receipt.
        db.upsert_entities_batch([], scan=page)
        scan = db.get_scan_state()
        run.after_step(index, {})
        assert scan["complete"] and db.get_scan_state() == scan
    run.finish({"ok": True, "data": {"after_artifacts": {"rescan": OperationText("ok", scan=scan)}}})
    assert not inspect(db)["run"]["needs_rescan"]


def test_failed_scan_invalidation_rolls_back_step_intent(db, monkeypatch):
    spec = plan()
    db.upsert_entities_batch([], scan=ScanPage(0, 0, 0, 0, {}, "replace"))
    scan = db.get_scan_state()
    run = PlanRun.start(db, spec, "atomic-intent")
    original = db._write_scan_state

    def fail_after_write(conn, state):
        original(conn, state)
        raise sqlite3.OperationalError("simulated scan update failure")

    monkeypatch.setattr(db, "_write_scan_state", fail_after_write)
    with pytest.raises(sqlite3.OperationalError, match="simulated scan update failure"):
        run.before_step(0, spec["steps"][0])
    assert db.get_scan_state() == scan
    data = inspect(db)
    assert data["run"]["status"] == "pending" and data["steps"][0]["status"] == "not_started"


@pytest.mark.parametrize(
    "rollback,status",
    [
        (None, "failed"),
        ({"ok": False}, "failed"),
        ({"ok": True, "undo": {"success": True}}, "rollback_requested"),
    ],
)
def test_failure_or_undo_request_does_not_claim_restoration(db, rollback, status):
    spec = plan()
    run = PlanRun.start(db, spec, "once")
    run.before_step(0, spec["steps"][0])
    run.finish(
        {
            "ok": False,
            "message": "DO_NOT_STORE",
            "data": {
                "failed_step": {"step_id": "step_1", "args": {"text": "DO_NOT_STORE"}},
                "rollback_status": rollback,
                "validation_summary": {"new_high_ids": ["issue1"]},
            },
        }
    )
    result = get_cad_plan_run(database=db)
    summary = result["data"]["run"]
    assert summary["status"] == status
    assert summary["needs_rescan"] and summary["evidence"]["failed_step_id"] == "step_1"
    assert summary["evidence"]["new_high_count"] == 1 and "DO_NOT_STORE" not in json.dumps(result)
    assert "scan_all_entities" in result["next_tools"]
    with pytest.raises(RunConflict):
        run.finish({"ok": False})
    with pytest.raises(RunConflict):
        run.after_step(0, {})


def test_identical_id_different_plan_or_options_rejected(db):
    spec = plan()
    run = PlanRun.start(db, spec, "same", options={"transactional": True, "verify": False})
    with pytest.raises(RunConflict) as conflict:
        PlanRun.start(db, spec, "same", options={"verify": False, "transactional": True})
    assert conflict.value.code == "duplicate_request"
    for other, options in [(plan(2), {"transactional": True, "verify": False}), (spec, {"transactional": False})]:
        with pytest.raises(RunConflict) as conflict:
            PlanRun.start(db, other, "same", options=options)
        assert conflict.value.code == "request_mismatch" and conflict.value.run_id == run.run_id
        assert "PRIVATE" not in str(conflict.value)
    a, b = PlanRun.start(db, spec), PlanRun.start(db, spec)
    assert a.run_id != b.run_id and inspect(db)["run"]["run_id"] == b.run_id
    assert not get_cad_plan_run(database=db, run_id=a.run_id, request_id="same")["ok"]


@pytest.mark.parametrize("field", ["thread_id", "conversation_id", "workspace_id", "drawing_id"])
def test_request_reservation_outlives_drawing_but_never_crosses_thread(db, field):
    initial = PlanRun.start(db, plan(), "client-001")
    db.configure_context(**{field: "other"})
    for query in [{}, {"run_id": initial.run_id}, {"request_id": initial.request_id}]:
        assert not get_cad_plan_run(database=db, **query)["ok"]
    with pytest.raises(RunConflict) as conflict:
        initial.before_step(0, plan()["steps"][0])
    assert conflict.value.code == "drawing_changed"
    if field == "drawing_id":
        with pytest.raises(RunConflict) as conflict:
            PlanRun.start(db, plan(), "client-001")
        assert conflict.value.code == "drawing_changed"
    else:
        fresh = PlanRun.start(db, plan(), "client-001")
        assert fresh.run_id != initial.run_id
        assert inspect(db)["run"]["run_id"] == fresh.run_id


@pytest.mark.parametrize("drawing_id", [None, "stable-id"])
def test_same_path_new_fingerprint_refuses_dispatch_and_retry(db, tmp_path, drawing_id):
    path = tmp_path / "revision.dwg"
    path.write_bytes(b"initial")
    db.activate_drawing("revision.dwg", str(path), drawing_id=drawing_id)
    spec = plan()
    run = PlanRun.start(db, spec, "retry")
    assert inspect(db)["run"]["run_id"] == run.run_id
    path.write_bytes(b"replacement with changed length")
    assert not get_cad_plan_run(database=db, run_id=run.run_id)["ok"]
    for table in ("cad_plan_runs", "cad_plan_steps"):
        assert db.execute(f"SELECT * FROM {table}", read_only=True)["count"] == 0
    with pytest.raises(RunConflict) as conflict:
        run.before_step(0, spec["steps"][0])
    assert conflict.value.code == "drawing_changed"
    with pytest.raises(RunConflict) as conflict:
        PlanRun.start(db, spec, "retry")
    assert conflict.value.code == "drawing_changed"
    db.activate_drawing("revision.dwg", str(path), drawing_id=drawing_id)
    assert not get_cad_plan_run(database=db, run_id=run.run_id)["ok"]
    with pytest.raises(RunConflict) as conflict:
        PlanRun.start(db, spec, "retry")
    assert conflict.value.code == "drawing_changed"


def test_only_one_concurrent_reservation_wins(db):
    barrier = threading.Barrier(6)

    def reserve(_):
        barrier.wait(timeout=10)
        try:
            return PlanRun.start(db, plan(), "concurrent")
        except RunConflict as exc:
            return exc

    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(reserve, range(6)))
    winners = [outcome for outcome in outcomes if isinstance(outcome, PlanRun)]
    assert len(winners) == 1
    assert all(outcome.run_id == winners[0].run_id for outcome in outcomes)
    assert all(outcome.code == "duplicate_request" for outcome in outcomes if isinstance(outcome, RunConflict))
    assert db.execute("SELECT run_id FROM cad_plan_runs", read_only=True)["count"] == 1


def test_mutation_or_reordering_cannot_replace_a_reserved_step(db):
    spec = plan(2)
    run = PlanRun.start(db, spec)
    for index, step in [(1, spec["steps"][1]), (0, {**spec["steps"][0], "args": {"x": 42}})]:
        with pytest.raises(RunConflict):
            run.before_step(index, step)
    with pytest.raises(RunConflict):
        run.after_step(0, {})
    run.before_step(0, spec["steps"][0])
    with pytest.raises(RunConflict):
        run.before_step(0, spec["steps"][0])
    with pytest.raises(RunConflict):
        run.finish({"ok": True})
    with pytest.raises(RunConflict):
        run.after_step(1, {})
    assert inspect(db)["run"]["pending_step"] == 0
    run.after_step(0, {"handles": ["A1"]})
    with pytest.raises(RunConflict):
        run.before_step(0, spec["steps"][0])
    complete_step(run, spec, i=1)
    run.finish({"ok": True})
    assert inspect(db)["run"]["status"] == "completed"
    assert inspect(db)["run"]["needs_rescan"]


def test_missing_step_receipt_blocks_dispatch_without_mutating_progress(db):
    spec = plan()
    run = PlanRun.start(db, spec)
    with db._conn() as conn:
        conn.execute("DELETE FROM cad_plan_steps WHERE run_id=?", (run.run_id,))
    with pytest.raises(RunConflict) as conflict:
        run.before_step(0, spec["steps"][0])
    assert conflict.value.code == "step_mismatch"
    state = inspect(db)["run"]
    assert state["status"] == "pending" and state["pending_step"] is None


def test_preflight_failure_keeps_only_safe_evidence(db):
    run = PlanRun.start(db, plan())
    run.finish({"ok": False, "data": {"phase": "preconditions", "preconditions": [{"text": "PRIVATE_ANNOTATION"}]}})
    result = inspect(db)
    assert result["run"]["evidence"]["phase"] == "preconditions"
    assert result["run"]["evidence"]["preconditions"] == 1
    assert result["steps"][0]["status"] == "not_started"
    assert "PRIVATE_" not in json.dumps(result)


def test_diagnostic_fields_cannot_persist_arbitrary_error_content(db):
    run = PlanRun.start(db, plan(), "diagnostics")
    run.finish({"ok": False, "data": {
        "phase": "PRIVATE_PHASE", "com_error": {"category": "PRIVATE_CATEGORY", "hresult": "PRIVATE_CODE",
                                               "message": "PRIVATE_MESSAGE"},
        "com_retry": {"attempt_count": "PRIVATE_COUNT", "attempts": ["PRIVATE_ATTEMPT"]},
    }})
    result = get_cad_plan_run(database=db, request_id="diagnostics")["data"]
    assert "PRIVATE_" not in json.dumps(result)
    assert not result["run"]["evidence"]["undo_requested"]


def test_non_json_requests_are_never_reserved(db):
    with pytest.raises(RunConflict) as conflict:
        PlanRun.start(db, plan(), "unused", options={"x": float("nan")})
    assert conflict.value.code == "invalid_request"
    assert PlanRun.start(db, plan(), "unused").request_id == "unused"


def test_run_and_vlm_sql_views_are_scoped_and_not_addressable_via_main(db):
    ensure_understanding_schema(db)
    one = PlanRun.start(db, plan(), "r")
    with db._conn() as conn:
        ctx = db.get_context()
        conn.execute(
            "INSERT INTO cad_vlm_findings(finding_id,workspace_id,drawing_id,conversation_id,thread_id) "
            "VALUES(?,?,?,?,?)",
            ("finding-1", ctx.workspace_id, ctx.drawing_id, ctx.conversation_id, ctx.thread_id),
        )
    for table in ("cad_plan_runs", "cad_plan_steps", "cad_vlm_findings"):
        assert db.execute(f"SELECT * FROM {table}", read_only=True)["count"] == 1
        with pytest.raises(sqlite3.DatabaseError):
            db.execute(f"SELECT * FROM main.{table}", read_only=True)
    raw = db.execute("SELECT * FROM cad_plan_runs", read_only=True)
    assert "request_digest" not in str(raw) and "drawing_revision" not in str(raw)
    db.configure_context(thread_id="other")
    for table in ("cad_plan_runs", "cad_plan_steps", "cad_vlm_findings"):
        assert db.execute(f"SELECT * FROM {table}", read_only=True)["count"] == 0
    assert one.run_id != PlanRun.start(db, plan(), "r").run_id


@pytest.mark.parametrize("request_id", ["", "   ", "line\nbreak", "x" * 129, 2, None])
def test_invalid_request_identifiers(db, request_id):
    if request_id is None:
        assert PlanRun.start(db, plan()).request_id is None
        return
    with pytest.raises(RunConflict) as exc:
        PlanRun.start(db, plan(), request_id)
    assert exc.value.code == "invalid_request_id"
    assert not get_cad_plan_run(database=db, request_id=request_id)["ok"]


@pytest.mark.parametrize("offset,limit", [(-1, 1), (True, 1), (0, 0), (0, 101), (0, "10"), (2**64, 2)])
def test_invalid_pagination(db, offset, limit):
    response = get_cad_plan_run(database=db, offset=offset, limit=limit)
    assert not response["ok"] and response["data"]["error_code"] == "invalid_page"


def test_step_evidence_is_bounded(db):
    spec = plan()
    spec["steps"][0]["step_id"] = "a" * 2048
    run = PlanRun.start(db, spec)
    run.before_step(0, spec["steps"][0])
    run.after_step(0, {"handles": [f"{i:X}" for i in range(10000)]})
    item = inspect(db)["steps"][0]
    assert len(item["step_id"]) == 128
    assert item["outputs"]["handles_count"] == 10000
    assert len(item["outputs"]["handles"]) == 32
    assert item["outputs"]["truncated"] is True
