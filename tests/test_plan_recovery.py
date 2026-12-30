"""Lost write receipts, protected rescan/recompile and the eight-hole offline matrix."""
from copy import deepcopy
import gc
import json
import sqlite3

import pytest

from cad_samples import BOLT, PATCH, bind_design, circle, ref, scan, wire
from src import server
from src.cad_database import CADDatabase
from src.cad_understanding import plan, run_history, workflow

EIGHT = {**BOLT, "count": 8}
TARGET = {**EIGHT, "hole_diameter": 10}


def measured(scene):
    return [circle(h, *c.Center[:2], r=c.Radius) for h, c in scene.entities.items()]


def install(scene, patch=None, surplus=False):
    rows, identity = bind_design(scene.db, EIGHT)
    if patch:
        rows[0]["geometry"]["center"][0] = 44
    for row in rows:
        scene.circle(row["handle"], *row["geometry"]["center"][:2], r=4.5)
    if surplus:
        scene.circle("BA", 200, 200)
    scan(scene.db, measured(scene))
    return dict(spec=TARGET, **identity, **({"patch": patch} if patch else {}))


def lost_receipt(scene, *, applied=True, patch=None, rollback=False, compact=False, surplus=False):
    args = install(scene, patch, surplus)
    batch = server.compile_cad_workflow(None, **args, compact=compact)["data"]["plan"]
    assert server.dry_run_cad_plan(None, batch)["ok"]
    scale = scene.entities["A3"].ScaleEntity
    actual = scale.side_effect

    def lost(*arguments):
        if applied:
            actual(*arguments)
        raise RuntimeError("LOST_PRIVATE_COM_RECEIPT")

    scale.side_effect = lost
    result = server.execute_cad_plan(None, batch, True, request_id="first", rollback_on_error=rollback,
                                     validate_after_plan=False)
    scale.side_effect = actual
    assert not result["ok"] and scale.call_count == 1
    data = result["data"]
    assert len(data["completed_steps"]) == 2 and data["failed_step"]["step_id"] == "scale_hole_003", result
    assert [w[1] for w in scene.writes] == (["A1", "A2", "A3"] if applied else ["A1", "A2"])
    assert scene.db.get_scan_state()["stale"]
    receipt = run_history.get_cad_plan_run(database=scene.db, request_id="first")["data"]
    assert receipt["run"]["status"] == ("rollback_requested" if rollback else "failed")
    assert receipt["run"]["completed_steps"] == 2 and receipt["run"]["pending_step"] == 2
    assert [item["status"] for item in receipt["steps"]] == ["read_back"]*2 + ["unconfirmed"] + ["not_started"]*5
    assert "LOST_PRIVATE_COM_RECEIPT" not in json.dumps(receipt)
    return {**args, "replan_from": {"run_id": data["run_id"], "stopped": True}}, data, batch


def replan(db, args, **updates):
    return workflow.compile_cad_workflow(database=db, **{**args, **updates})


def execute(batch, request_id="again", allow=True):
    return plan.execute_cad_plan(batch, allow_modify=allow, request_id=request_id, validate_after_plan=False)


@pytest.mark.parametrize("applied,patch", [(True, PATCH), (False, None)])
def test_wire_recovery_from_expired_compact_requires_fresh_review_and_request(native_drawing, applied, patch):
    scene = native_drawing
    args, result, short = lost_receipt(scene, applied=applied, patch=patch, compact=True)
    info = wire("get_cad_plan_run", request_id="first")["data"]
    assert info["recovery"] == result["recovery"]
    assert info["recovery"]["unconfirmed_steps"] == ["scale_hole_003"]
    assert info["recovery"]["other_not_run"] == [f"scale_hole_{i:03d}" for i in range(4, 9)]
    assert info["recovery"]["rescan"]["mode"] == "replace"
    assert not replan(scene.db, args)["ok"]
    scan_id = scan(scene.db, measured(scene))
    assert not server.validate_cad_plan(None, short)["ok"]
    reads = scene.doc.HandleToObject.call_count
    data = wire("compile_cad_workflow", **args)["data"]
    assert data["step_count"] == (5 if applied else 6)
    assert data["recovery"]["run_id"] == result["run_id"] and not data["recovery"]["replay_allowed"]
    assert data["recovery"]["scan_id"] == scan_id
    proposal = data["plan"]
    assert [s["args"]["handle"] for s in proposal["steps"]] == [f"A{i}" for i in range(4 if applied else 3, 9)]
    assert not execute(proposal)["ok"]
    tampered = deepcopy(proposal)
    tampered["steps"][0]["args"]["scale"] *= 3
    assert not plan.dry_run_cad_plan(tampered)["ok"]
    validated = wire("validate_cad_plan", plan=proposal)["data"]["plan"]
    reviewed = wire("dry_run_cad_plan", plan=validated)["data"]["reviewed_plan"]
    assert scene.doc.HandleToObject.call_count == reads and scene.db.get_scan_state()["scan_id"] == scan_id
    assert not execute(reviewed, None)["ok"] and not execute(reviewed, allow=False)["ok"]
    assert not execute(reviewed, "first")["ok"] and len(scene.writes) == 2 + applied
    wire("execute_cad_plan", plan=reviewed, request_id="second", allow_modify=True, validate_after_plan=False)
    assert [w[1] for w in scene.writes] == [f"A{i}" for i in range(1, 9)]
    assert all(c.Radius == 5 for c in scene.entities.values())
    assert scene.entities["A1"].Center[0] == (44 if patch else 42)
    assert not execute(reviewed, "second")["ok"] and len(scene.writes) == 8


def test_all_256_measured_states_compile_exact_pending_handles_pivots_and_ratios(native_drawing):
    scene = native_drawing
    args, _, _ = lost_receipt(scene, patch=PATCH, rollback=True)
    rows = measured(scene)
    calls = scene.doc.HandleToObject.call_count
    for mask in range(256):
        expected = {}
        for bit, row in enumerate(rows):
            done = mask & (1 << bit)
            row["geometry"]["radius"] = 5 if done else 4.5
            if not done:
                expected[row["handle"]] = row["geometry"]["center"]
        scan(scene.db, rows)
        result = replan(scene.db, args)
        assert result["ok"], (mask, result)
        data = result["data"]
        assert data["step_count"] == 8-mask.bit_count()
        if not expected:
            assert data["status"] == "satisfied" and data["plan"] is None
            continue
        steps = data["plan"]["steps"]
        assert all(s["op"] == "scale_entity" and s["args"]["scale"] == 10/9 for s in steps)
        assert {s["args"]["handle"]: s["args"]["base_point"] for s in steps} == expected
    assert len(scene.writes) == 3 and scene.doc.HandleToObject.call_count == calls


def test_original_request_bound_to_receipt_and_not_to_expired_server_keys(native_drawing, monkeypatch):
    scene = native_drawing
    args, data, _ = lost_receipt(scene, patch=PATCH, compact=True)
    db = scene.db
    scan(db, measured(scene))
    reopened = CADDatabase(db.db_path)
    reopened.configure_context(**vars(db.get_context()))
    monkeypatch.setattr("src.cad_understanding.workflow_patch._SEAL_KEY", b"fresh process")
    monkeypatch.setattr("src.cad_understanding.plan_compiler._REVIEW_KEY", b"new preview key")
    restored = replan(reopened, args)
    assert restored["ok"] and restored["data"]["step_count"] == 5, restored
    marker = args["replan_from"]
    for invalid in ({"bindings": {}}, {"binding_id": None}, {"patch": None},
                    {"patch": {"update_fields": ["hole_diameter"]}},
                    {"spec": {**TARGET, "hole_diameter": 11}}, {"mode": "create"},
                    {"replan_from": {}}, {"replan_from": {**marker, "stopped": 1}},
                    {"replan_from": {**marker, "stopped": False}}, {"replan_from": {**marker, "force": True}},
                    {"replan_from": {**marker, "run_id": "bogus"}}):
        denied = replan(reopened, args, **invalid)
        assert not denied["ok"] and not denied["data"].get("plan"), (invalid, denied)
    assert not server.compile_cad_workflow(None, compact=True, **args)["ok"]
    for changed in ({"thread_id": "other"}, {"conversation_id": "another"}, {"workspace_id": "elsewhere"},
                    {"drawing_name": "other.dwg", "drawing_path": "other.dwg"}):
        reopened.configure_context(**{**vars(db.get_context()), **changed})
        scan(reopened, measured(scene))
        assert not replan(reopened, args)["ok"]
        history = run_history.get_cad_plan_run(database=reopened, run_id=data["run_id"])
        assert not history["ok"] and data["run_id"] not in str(history)
    with pytest.raises(sqlite3.DatabaseError):
        db.execute("SELECT * FROM main.cad_plan_recovery", read_only=True)
    assert len(scene.writes) == 3


@pytest.mark.parametrize("change", ["center", "radius", "normal", "remove", "extra", "surplus", "unbound"])
def test_replan_fails_closed_on_protected_geometry_or_target_drift(native_drawing, change):
    scene = native_drawing
    args, _, _ = lost_receipt(scene, patch=None if change == "surplus" else PATCH, surplus=True)
    rows = measured(scene)
    if change == "center":
        rows[1]["geometry"]["center"][0] += 1
    elif change == "radius":
        rows[1]["geometry"]["radius"] = 5.5
    elif change == "normal":
        rows[1]["geometry"]["normal"] = [0, 0, -1]
    elif change == "remove":
        rows.pop(0)
    elif change == "extra":
        rows.append(circle("D2", 120, 200))
    else:
        rows[-1]["geometry"]["radius"] += 1
    scan(scene.db, rows)
    result = replan(scene.db, args)
    assert not result["ok"] and result["data"]["status"] == "blocked"
    assert not result["data"].get("plan") and result["data"]["recovery"]["manual_review"]
    assert len(scene.writes) == 3


def test_no_assumed_stop_or_rescan_before_final_receipt(native_drawing):
    scene = native_drawing
    args = install(scene)
    batch = plan.validate_cad_plan(workflow.compile_cad_workflow(database=scene.db, **args)["data"]["plan"])["data"]["plan"]
    run = run_history.PlanRun.start(scene.db, batch, "pending")
    run.before_step(0, batch["steps"][0])
    marker = {"run_id": run.run_id, "stopped": True}
    scan(scene.db, measured(scene))
    assert not replan(scene.db, args, replan_from=marker)["ok"]
    run.finish({"ok": False, "data": {"phase": "dispatch"}})
    assert not replan(scene.db, args, replan_from=marker)["ok"]
    scan(scene.db, measured(scene), more=1)
    assert not replan(scene.db, args, replan_from=marker)["ok"]
    scan(scene.db, measured(scene))
    assert replan(scene.db, args, replan_from=marker)["ok"]
    abandoned = run_history.PlanRun.start(scene.db, batch, "lost")
    abandoned.before_step(0, batch["steps"][0])
    marker["run_id"] = abandoned.run_id
    del abandoned
    gc.collect()
    scan(scene.db, measured(scene))
    result = replan(scene.db, args, replan_from=marker)
    assert not result["ok"] and result["data"]["recovery"]["manual_review"]
    assert not scene.writes


def test_failure_impact_includes_existing_aliases_and_explicit_dependents(native_drawing):
    scene = native_drawing
    scene.circle()
    scan(scene.db, [circle()])
    scene.entities["C1"].ScaleEntity.side_effect = RuntimeError("write result unknown")
    move = {"op": "move_entity", "args": {"handle": "C1", "from_point": [30, 40], "to_point": [31, 40]}}
    draw = {"op": "draw_circle", "args": {"center_x": 60, "center_y": 10, "radius": 5}}
    batch = {"variables": {"alias": "c1"}, "steps": [
        {**move, "save_as": "$moved", "step_id": "prep"},
        {"op": "scale_entity", "step_id": "failed", "args": {
            "handle": "$moved", "base_point": [31, 40], "scale": 2}, "save_as": "$scaled"},
        {**draw, "step_id": "unrelated"},
        {**move, "step_id": "literal"},
        {**move, "step_id": "via_variable", "args": {**move["args"], "handle": "$alias"}},
        {**move, "step_id": "via_output", "args": {**move["args"], "handle": "$scaled"}},
        {**draw, "step_id": "explicit", "depends_on": ["literal"]},
    ]}
    result = execute(batch)
    assert not result["ok"] and len(scene.writes) == 1
    assert scene.entities["C1"].ScaleEntity.call_count == 1
    info = result["data"]["recovery"]
    assert info["failed_step_id"] == "failed"
    assert info["dependent_steps"] == ["literal", "via_variable", "via_output", "explicit"]
    assert info["unconfirmed_steps"] == ["failed"] and info["other_not_run"] == ["unrelated"]
    assert info["manual_review"] and info["rescan"]["inspect_handles"] == ["C1"]
    scan(scene.db, measured(scene))
    marker = {"stopped": True, "run_id": result["data"]["run_id"]}
    assert not replan(scene.db, {"spec": TARGET, "replan_from": marker})["ok"]


def test_invalid_native_input_propagates_through_parameter_reads_before_dispatch(native_drawing):
    scene = native_drawing
    scene.circle()
    scan(scene.db, [circle()])
    first = {"op": "draw_line", "args": {"start_x": 1, "start_y": 0, "end_x": 2, "end_y": 0}}
    draw = {"op": "draw_circle", "args": {"center_x": 0, "center_y": 0, "radius": {"param": "size"}}}
    batch = {"geometry_refs": {"r": ref(scene.db, "C1", "radius")},
             "derived": {"size": {"op": "add", "args": [{"geometry": "r"}, 1]}},
             "steps": [first, draw, first, {**draw, "save_as": "$b"},
                       {"op": "delete_entity", "args": {"handle": "$b"}}]}
    approved = plan.dry_run_cad_plan(batch)["data"]["reviewed_plan"]
    draw_line = scene.doc.ModelSpace.AddLine.side_effect

    def drift(*args):
        scene.entities["C1"].Radius += 2
        return draw_line(*args)

    scene.doc.ModelSpace.AddLine.side_effect = drift
    result = execute(approved)
    info = result["data"]["recovery"]
    assert info["failed_step_id"] == "step_2" and info["unconfirmed_steps"] == []
    assert info["invalid_references"] == [{"name": "r", "reason": "geometry_changed"}]
    assert info["affected_parameters"] == ["size"]
    assert info["dependent_steps"] == ["step_4", "step_5"] and info["other_not_run"] == ["step_3"]
    assert len(scene.writes) == 1
    receipt = run_history.get_cad_plan_run(request_id="again", database=scene.db)["data"]
    assert receipt["steps"][1]["status"] == "not_started" and receipt["recovery"] == info


def test_new_output_aliases_share_a_failure_even_without_direct_dependency(native_drawing):
    scene = native_drawing
    draw = scene.doc.ModelSpace.AddCircle.side_effect

    def with_bad_readback(*args):
        circle = draw(*args)
        circle.ScaleEntity.side_effect = RuntimeError("unconfirmed")
        return circle

    scene.doc.ModelSpace.AddCircle.side_effect = with_bad_readback
    batch = {"steps": [
        {"op": "draw_circle", "args": {"center_x": 1, "center_y": 2, "radius": 2}, "save_as": "$a"},
        {"op": "move_entity", "args": {"handle": "$a", "from_point": [1, 2], "to_point": [3, 4]}, "save_as": "$b"},
        {"op": "scale_entity", "args": {"handle": "$b", "base_point": [3, 4], "scale": 2}},
        {"op": "delete_entity", "args": {"handle": "$a"}},
    ]}
    failure = execute(batch)
    assert len(scene.writes) == 2 and scene.entities["F1"].ScaleEntity.call_count == 1
    assert failure["data"]["recovery"]["dependent_steps"] == ["step_4"]
    assert failure["data"]["recovery"]["rescan"]["inspect_handles"] == ["F1"]


def test_design_changes_between_steps_stop_before_wrong_pivot(native_drawing):
    scene = native_drawing
    args = install(scene, PATCH)
    batch = server.compile_cad_workflow(None, **args)["data"]["plan"]
    first = scene.entities["A1"].ScaleEntity.side_effect

    def external_edit(*args):
        first(*args)
        scene.entities["A2"].Center[0] += 1

    scene.entities["A1"].ScaleEntity.side_effect = external_edit
    result = execute(batch)
    assert not result["ok"] and len(scene.writes) == 1
    assert not scene.entities["A2"].ScaleEntity.called
    info = result["data"]["recovery"]
    assert info["unconfirmed_steps"] == [] and info["failed_step_id"] == "scale_hole_002"
    assert info["invalid_references"] == [{"name": "A2", "reason": "condition_failed"}]
    assert scene.db.get_scan_state()["stale"]


def test_actual_document_switch_during_dispatch_never_advances(native_drawing):
    from types import SimpleNamespace

    scene = native_drawing
    args = install(scene)
    batch = server.compile_cad_workflow(None, **args)["data"]["plan"]
    original = scene.entities["A2"].ScaleEntity.side_effect

    def switched(*args):
        original(*args)
        scene.ctrl.acad.ActiveDocument = SimpleNamespace(Name=scene.doc.Name, FullName=scene.doc.FullName)

    scene.entities["A2"].ScaleEntity.side_effect = switched
    result = plan.execute_cad_plan(batch, allow_modify=True, request_id="swapped", rollback_on_error=False,
                                   validate_after_plan=False)
    assert not result["ok"] and not scene.entities["A3"].ScaleEntity.called
    assert result["data"]["recovery"]["unconfirmed_steps"] == ["scale_hole_002"]
    assert len(scene.writes) == 2 and scene.db.get_scan_state()["stale"]


def test_tampered_original_plan_and_stop_before_first_step_require_manual_review(native_drawing):
    scene = native_drawing
    args = install(scene)
    batch = server.compile_cad_workflow(None, **args)["data"]["plan"]
    batch["preconditions"].pop()
    scene.entities["A1"].ScaleEntity.side_effect = RuntimeError("lost")
    failure = execute(batch)
    assert not failure["ok"] and failure["data"]["recovery"]["manual_review"]
    scan(scene.db, measured(scene))
    assert not replan(scene.db, args, replan_from={"stopped": True, "run_id": failure["data"]["run_id"]})["ok"]
    assert not scene.writes


def test_interrupted_design_intent_is_routed_to_receipt_first():
    from src.route_state import next_route

    route = next_route(["compile_cad_workflow"], "法兰扩孔计划中断", "scanned",
                       {"compile_cad_workflow": True, "get_cad_plan_run": True})
    assert route["next_action"] == {"tool": "get_cad_plan_run", "arguments": {}}


def test_replan_of_replan_after_move_keeps_original_measurements(native_drawing):
    scene = native_drawing
    args = install(scene)
    scene.entities["A1"].Center[0] = 44
    scan(scene.db, measured(scene))
    original = workflow.compile_cad_workflow(database=scene.db, **args)["data"]["plan"]
    assert [s["op"] for s in original["steps"][:2]] == ["move_entity", "scale_entity"]
    failure = scene.entities["A1"].ScaleEntity
    scale = failure.side_effect
    failure.side_effect = RuntimeError("stopped after moving")
    stopped = plan.execute_cad_plan(original, allow_modify=True, validate_after_plan=False,
                                    request_id="original", rollback_on_error=False)
    assert not stopped["ok"] and [w[0] for w in scene.writes] == ["move"]
    for number, remaining in enumerate([8, 7]):
        scan(scene.db, measured(scene))
        marker = {"run_id": stopped["data"]["run_id"], "stopped": True}
        data = replan(scene.db, args, replan_from=marker)["data"]
        assert data["step_count"] == remaining
        assert all(s["op"] == "scale_entity" for s in data["plan"]["steps"])
        reviewed = plan.dry_run_cad_plan(data["plan"])["data"]["reviewed_plan"]
        if not number:
            def lost(*call):
                scale(*call)
                raise RuntimeError("receipt lost again")

            failure.side_effect = lost
        stopped = plan.execute_cad_plan(reviewed, allow_modify=True, validate_after_plan=False,
                                        request_id=f"recovery-{number}", rollback_on_error=False)
        assert stopped["ok"] is bool(number), stopped
    assert scene.entities["A1"].Center == [42, 0, 0] and scene.entities["A1"].Radius == 5
    assert [w[1] for w in scene.writes] == ["A1", *[f"A{i}" for i in range(1, 9)]]


def test_changed_scan_and_late_rejected_source_produce_no_receipt(native_drawing):
    scene = native_drawing
    scene.circle()
    scan(scene.db, [circle()])
    source = {"geometry_refs": {"r": ref(scene.db, "C1", "radius")}, "steps": [
        {"op": "draw_circle", "args": {"center_x": 1, "center_y": 2}, "ref_args": {"radius": "r"}}]}
    reviewed = plan.dry_run_cad_plan(source)["data"]["reviewed_plan"]
    scan(scene.db, [circle(r=9)])
    rejected = execute(reviewed)
    assert not rejected["ok"] and not scene.writes
    assert rejected["data"]["recovery"]["invalid_references"] == [{"name": "r", "reason": "stale"}]
    assert not run_history.get_cad_plan_run(request_id="again", database=scene.db)["ok"]


def test_report_size_is_independent_of_the_total_number_of_steps(native_drawing):
    scene = native_drawing
    scene.doc.ModelSpace.AddCircle.side_effect = RuntimeError("restricted native output")
    draw = {"op": "draw_circle", "args": {"center_x": 0, "center_y": 0, "radius": 3}}
    batch = {"steps": [draw] * 120}
    result = execute(batch)
    assert not result["ok"] and not scene.writes and scene.doc.ModelSpace.AddCircle.call_count == 1
    info = result["data"]["recovery"]
    assert info["manual_review"] and info["truncated"] and len(info["other_not_run"]) == 32
    assert info["unconfirmed_steps"] == ["step_1"]
    assert "restricted native output" not in json.dumps(run_history.get_cad_plan_run(database=scene.db))
