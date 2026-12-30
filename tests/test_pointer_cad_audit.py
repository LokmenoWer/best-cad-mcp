"""Regression cases from the pointer audit. Only COM is simulated."""
import pytest

from cad_samples import circle, line, scan, wire
from src.cad_understanding import analysis, constraints, plan, run_history
from src.cad_understanding.common import all_annotations, clean_row


def proposal(scene, *, diameter=False, count=1, factor=1, normal=True):
    rows = []
    for i in range(1, count + 1):
        handle = f"C{i}"
        x = 30 + (i-1)*90
        scene.circle(handle, x=x)
        row = circle(handle, x=x)
        if not normal:
            del row["geometry"]["normal"]
        rows.extend([row, {
            "handle": f"D{i}", "type": "AcDbDiametricDimension" if diameter else "AcDbRadialDimension",
            "geometry": {"measurement": (10 if diameter else 5)*factor, "text_override": "Ø12" if diameter else "R6",
                         "associated_handles": [handle], "center": [x, 40, 0], "linear_scale_factor": factor},
            "bbox": [x, 40, x+8, 48],
        }])
    scan(scene.db, rows)
    assert constraints.extract_drawing_constraints(database=scene.db)["ok"]
    result = constraints.propose_constraint_repair_plan(database=scene.db)
    assert result["ok"], result
    return result["data"]["plan"]


@pytest.mark.parametrize("validate", [False, True])
@pytest.mark.parametrize("change", ["center", "radius", "layer", "normal", "deleted", "none"])
def test_reviewed_circle_is_pinned_before_any_writes(native_drawing, validate, change):
    scene = native_drawing
    repair = proposal(scene)
    assert repair["steps"][0]["args"] == {"handle": "C1", "base_point": [30, 40, 0], "scale": 1.2}
    preview = plan.dry_run_cad_plan(repair)
    assert preview["ok"] and not scene.writes
    obj = scene.entities["C1"]
    if change == "deleted":
        del scene.entities["C1"]
        scene.doc.ModelSpace.Count = 0
    elif change != "none":
        setattr(obj, change.title(), {"center": [40, 40, 0], "radius": 4, "layer": "other", "normal": [0, 0, -1]}[change])
    result = plan.execute_cad_plan(repair, allow_modify=True, validate_after_plan=validate, request_id="review")
    receipt = run_history.get_cad_plan_run(request_id="review", database=scene.db)["data"]["run"]
    if change == "none":
        assert result["ok"], result
        assert scene.writes == [("scale", "C1", [30, 40, 0], 1.2)]
        assert obj.Center == [30, 40, 0] and obj.Radius == 6
        assert receipt["status"] == "completed" and receipt["completed_steps"] == 1
        assert result["data"]["final_checks"][0]["ok"]
    else:
        assert not result["ok"], (obj.Center, obj.Radius)
        assert scene.writes == [] and not scene.doc.StartUndoMark.called
        assert receipt["status"] == "failed" and receipt["completed_steps"] == 0
        assert receipt["evidence"]["phase"] == "preconditions"
        if change == "center":
            assert obj.Center == [40, 40, 0] and obj.Radius == 5


def test_second_changed_circle_blocks_entire_batch(native_drawing):
    repair = proposal(native_drawing, count=2)
    assert len(repair["steps"]) == 2
    native_drawing.entities[repair["steps"][-1]["args"]["handle"]].Center[0] += 5
    result = plan.execute_cad_plan(repair, allow_modify=True, validate_after_plan=False)
    assert not result["ok"] and not native_drawing.writes
    assert len(result["data"]["preconditions"]) == 2


def test_diameter_plan_and_legacy_missing_normal_on_wire(native_drawing):
    repair = proposal(native_drawing, diameter=True, normal=False)
    assert repair["steps"][0]["postconditions"][0]["type"] == "diameter"
    preview = wire("dry_run_cad_plan", plan=repair)["data"]
    circle_before = {"center": [30, 40, 0], "layer": "0", "radius": 5}
    assert preview["preconditions"][0]["value"] == circle_before
    assert preview["postconditions"][0]["value"] == {**circle_before, "radius": 6}
    wire("execute_cad_plan", plan=repair, allow_modify=True, validate_after_plan=False, request_id="diameter")
    assert len(native_drawing.writes) == 1


def test_final_center_must_match_even_if_radius_passes(native_drawing, monkeypatch):
    repair = proposal(native_drawing)
    ctrl = native_drawing.ctrl
    real = ctrl.read_condition_value

    def changed_after_transform(handle, kind):
        if kind == "radius" and native_drawing.writes:
            native_drawing.entities[handle].Center[0] += 2
        return real(handle, kind)

    monkeypatch.setattr(ctrl, "read_condition_value", changed_after_transform)
    result = plan.execute_cad_plan(repair, allow_modify=True, request_id="indirect", validate_after_plan=False)
    assert not result["ok"] and len(native_drawing.writes) == 1
    assert result["data"]["phase"] == "final_checks"
    assert result["data"]["postconditions"][0]["ok"]
    assert not result["data"]["final_checks"][0]["ok"]
    assert result["data"]["rollback_status"]["ok"]
    assert native_drawing.db.get_scan_state()["stale"]
    run = run_history.get_cad_plan_run(request_id="indirect", database=native_drawing.db)["data"]["run"]
    assert run["status"] == "rollback_requested"


@pytest.mark.parametrize("journal", [True, False])
def test_same_handle_in_newly_scanned_drawing_is_not_original(native_drawing, tmp_path, journal):
    scene = native_drawing
    repair = proposal(scene)
    scene.doc.Name, scene.doc.FullName = "b.dwg", str(tmp_path / "b.dwg")
    scene.db.activate_drawing(scene.doc.Name, scene.doc.FullName)
    scan(scene.db, [circle()])
    result = plan.execute_cad_plan(repair, allow_modify=True, record_run=journal, validate_after_plan=False)
    assert not result["ok"] and not scene.writes
    assert result["data"]["error_code"] == "drawing_changed"


def test_scaled_dimension_requires_review(native_drawing):
    repair = proposal(native_drawing, factor=2)
    assert not repair["steps"] and repair["alternatives"] and not native_drawing.writes


def test_ambiguous_and_incomplete_circles_do_not_become_writes(cad_cache):
    dim = {"handle": "D1", "type": "AcDbRadialDimension",
           "geometry": {"measurement": 5, "text_override": "R6", "center": [30, 40, 0]}}
    rows = [circle(), circle("C2"), dim]
    scan(cad_cache, rows)
    assert constraints.extract_drawing_constraints(database=cad_cache)["ok"]
    assert not constraints.propose_constraint_repair_plan(database=cad_cache)["data"]["plan"]["steps"]
    rows[0]["geometry"]["normal"] = [1, 1, 0]
    dim["geometry"]["associated_handles"] = ["C1"]
    scan(cad_cache, [rows[0], dim])
    assert constraints.extract_drawing_constraints(database=cad_cache)["ok"]
    repair = wire("propose_constraint_repair_plan")["data"]["plan"]
    assert not repair["steps"] and repair["alternatives"]


def test_guard_values_are_independent_of_editable_pivot(native_drawing):
    repair = proposal(native_drawing)
    repair["steps"][0]["args"]["base_point"][0] = 20
    assert repair["preconditions"][0]["value"]["center"][0] == 30
    assert repair["postconditions"][0]["value"]["center"][0] == 30


def test_explain_limits_after_handle_filtering_and_keeps_scopes(cad_cache, tmp_path):
    db = cad_cache
    scan(db, [line("A0"), line("A1"), line("A2")])
    db.upsert_spatial_annotation("original", annotation_id="first", entity_handle="A0")
    db.upsert_spatial_annotation("later", annotation_id="later", entity_handle="A1")
    # Populate the rest in a single transaction and force ties on updated_at.
    ctx = db.get_context()
    with db._conn() as conn:
        conn.executemany("""
            INSERT INTO cad_spatial_annotations
                (annotation_id, native_annotation_id, label, target_kind, entity_handle, native_entity_handle,
                 workspace_id, drawing_id, conversation_id, thread_id)
            SELECT ?, ?, 'mark', 'entity', entity_handle, native_entity_handle,
                   workspace_id, drawing_id, conversation_id, thread_id
            FROM cad_spatial_annotations WHERE annotation_id=?
        """, [(db._annotation_key(str(i)), str(i), db._annotation_key("later")) for i in range(1000)])
        conn.execute("UPDATE cad_spatial_annotations SET updated_at='2026-01-01'")
    assert len(all_annotations(db)) == 1000
    actual = wire("explain_entity", handle="A0")["data"]["related_annotations"]
    assert actual == [clean_row(row) for row in db.list_spatial_annotations(entity_handle="A0")]
    assert [item["annotation_id"] for item in actual] == ["first"]
    assert analysis.explain_entity("A2", db)["data"]["related_annotations"] == []
    limited = analysis.explain_entity("A1", db)["data"]["related_annotations"]
    assert [row["annotation_id"] for row in limited] == list(map(str, reversed(range(1000))))
    db.configure_context(thread_id="other")
    assert analysis.explain_entity("A0", db)["data"]["related_annotations"] == []
    db.configure_context(thread_id=ctx.thread_id)
    db.activate_drawing("other.dwg", str(tmp_path / "other.dwg"))
    scan(db, [line("A0")])
    assert analysis.explain_entity("A0", db)["data"]["related_annotations"] == []
