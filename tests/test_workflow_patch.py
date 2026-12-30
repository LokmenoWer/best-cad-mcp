"""A diameter patch never translates features or silently claims full reconciliation."""
from copy import deepcopy

import pytest

from cad_samples import BOLT, PATCH, bind_design, circle, line, scan, wire
from src import server
from src.cad_understanding import plan, workflow

TARGET = {**BOLT, "hole_diameter": 10}
RING = {"kind": "ring", "center": [0, 0], "layer": "0", "outer_diameter": 110, "bore_diameter": 30}
FLANGE = {**RING, **BOLT, "kind": "flange", "hub_diameter": 48}
GRID = {"kind": "hole_grid", "center": [0, 0], "rows": 2, "columns": 2, "layer": "0",
        "column_spacing": 18, "row_spacing": 20, "hole_diameter": 9}


def compile_patch(db, identity, spec=TARGET, patch=PATCH):
    return workflow.compile_cad_workflow(spec, database=db, patch=patch, **identity)


def test_drifted_hole_legacy_reconciles_patch_preserves_and_default_blocks(cad_cache):
    db = cad_cache
    rows, identity = bind_design(db)
    rows[0]["geometry"]["center"][0] = 44
    scan(db, rows)
    legacy = workflow.compile_cad_workflow(TARGET, database=db, **identity)["data"]
    assert [s["op"] for s in legacy["plan"]["steps"]] == ["move_entity", "scale_entity", "scale_entity"]
    assert legacy["plan"]["steps"][0]["args"]["to_point"] == [42, 0, 0]
    assert "patch" not in legacy and "workflow_patch" not in legacy["plan"]
    patch = compile_patch(db, identity)
    assert patch["ok"], patch
    data = patch["data"]
    steps = data["plan"]["steps"]
    assert [s["op"] for s in steps] == ["scale_entity", "scale_entity"]
    assert [s["args"]["scale"] for s in steps] == pytest.approx([10/9, 10/9])
    assert steps[0]["args"]["base_point"] == [44, 0, 0]
    assert data["plan"]["plan_id"] != legacy["plan"]["plan_id"]
    assert data["patch"]["differences"][0]["field"] == "center"
    assert data["patch"]["differences"][0]["current"] == [44, 0, 0]
    assert data["patch"]["selected"] == ["hole_001", "hole_002"]
    blocked = compile_patch(db, identity, patch={"update_fields": ["hole_diameter"]})
    assert not blocked["ok"] and blocked["data"]["status"] == "blocked"
    assert blocked["data"]["patch"]["conflicts"][0]["field"] == "center"
    assert "plan" not in blocked["data"]


def test_three_way_selected_field_conflict_and_idempotence(cad_cache):
    db = cad_cache
    rows, identity = bind_design(db)
    baseline = compile_patch(db, identity, BOLT)["data"]["patch"]["current_state"]
    patch = {**PATCH, "confirmed_state": baseline}
    rows[0]["geometry"]["radius"] = 5.5
    scan(db, rows)
    rejected = compile_patch(db, identity, patch=patch)
    assert not rejected["ok"] and "plan" not in rejected["data"]
    conflict = rejected["data"]["patch"]["conflicts"][0]
    assert (conflict["confirmed"], conflict["current"], conflict["requested"]) == (9, 11, 10)
    no_baseline = compile_patch(db, identity)["data"]["patch"]
    assert "confirmed" not in str(no_baseline)
    rows[0]["geometry"]["radius"] = 5
    scan(db, rows)
    change = compile_patch(db, identity, patch=patch)["data"]
    assert [s["args"]["handle"] for s in change["plan"]["steps"]] == ["A2"]
    rows[1]["geometry"]["radius"] = 5
    scan(db, rows)
    done = compile_patch(db, identity, patch=patch)["data"]
    assert done["step_count"] == 0 and done["plan"] is None and done["status"] == "satisfied"
    for field in ("binding_id", "drawing_id", "workspace_id", "structure", "circles"):
        bad = {**baseline, field: "different"}
        assert not compile_patch(db, identity, patch={**patch, "confirmed_state": bad})["ok"]


@pytest.mark.parametrize(("spec", "changes", "count"), [
    (RING, {"bore_diameter": 34}, 1), (FLANGE, {"bore_diameter": 34, "hole_diameter": 10}, 3),
    (FLANGE, {"hole_diameter": 10}, 2), (GRID, {"hole_diameter": 10}, 4),
])
def test_patch_is_limited_to_bound_radii_and_protects_each_circle(cad_cache, spec, changes, count):
    db = cad_cache
    rows, identity = bind_design(db, spec)
    for row in rows:
        row["geometry"]["normal"] = [0, 0, -1]
    scan(db, [*rows, circle("F0", x=500), line("C0")])
    result = compile_patch(db, identity, {**spec, **changes}, {"update_fields": list(changes)})
    assert result["ok"], result
    batch = result["data"]["plan"]
    assert len(batch["steps"]) == count
    assert all(s["op"] == "scale_entity" and s["args"]["handle"] in identity["bindings"].values() for s in batch["steps"])
    assert len(batch["preconditions"]) == len(batch["postconditions"]) == len(rows)+1
    assert all(c["value"]["normal"] == [0, 0, -1] for c in batch["postconditions"] if c["target"] != "F0")
    assert {p["target"] for p in batch["preserve"]} >= {"F0"}
    assert not set(["F0", "C0"]) & {s["args"]["handle"] for s in batch["steps"]}
    changed = deepcopy(batch)
    changed["steps"][0]["args"]["base_point"][0] += 10
    assert not plan.validate_cad_plan(changed)["ok"]


@pytest.mark.parametrize("patch", [
    {}, [], {"update_fields": []}, {"update_fields": ["hole_diameter", "hole_diameter"]},
    {"update_fields": ["hole_diameter"], "unrecognized": 1},
    {"update_fields": ["center"]}, {"update_fields": ["bore_diameter"]},
    {"update_fields": ["hole_diameter"], "on_external_change": "overwrite"},
    {"update_fields": ["hole_diameter"], "confirmed_state": {}},
])
def test_invalid_patch_is_never_an_implicit_reconcile(cad_cache, patch):
    _, identity = bind_design(cad_cache)
    rejected = compile_patch(cad_cache, identity, patch=patch)
    assert not rejected["ok"] and "plan" not in rejected["data"]


def test_complete_verified_live_map_is_required(cad_cache, tmp_path):
    db = cad_cache
    rows, identity = bind_design(db)
    for mapping in ({}, {"hole_001": "A1"}, {"hole_001": "A1", "hole_002": "A1"}):
        binding = {"bindings": mapping, "binding_id": workflow.feature_binding_id(db, mapping)}
        assert not compile_patch(db, binding)["ok"]
    assert not compile_patch(db, {"bindings": identity["bindings"]})["ok"]
    assert not workflow.compile_cad_workflow(TARGET, database=db, mode="create", patch=PATCH)["ok"]
    db.mark_scan_stale()
    assert not compile_patch(db, identity)["ok"]
    db.activate_drawing("other", str(tmp_path / "other.dwg"))
    scan(db, rows)
    assert not compile_patch(db, identity)["ok"]


@pytest.mark.parametrize(("spec", "role", "center"), [
    (BOLT, "hole_001", [-33, 0, 0]), (FLANGE, "hole_001", [52, 0, 0]),
    (FLANGE, "hole_001", [28, 0, 0]), (FLANGE, "bore", [0.1, 0, 0]),
    (GRID, "hole_001_001", [9, -0.5, 0]),
])
def test_real_layout_must_still_fit(cad_cache, spec, role, center):
    db = cad_cache
    rows, identity = bind_design(db, spec)
    row = next(r for r in rows if r["handle"] == identity["bindings"][role])
    row["geometry"]["center"] = center
    scan(db, rows)
    result = compile_patch(db, identity, {**spec, "hole_diameter": 10})
    assert not result["ok"] and result["data"]["status"] == "blocked"


def test_compact_and_expanded_patch_are_equally_protected_on_wire(native_drawing):
    scene = native_drawing
    rows, identity = bind_design(scene.db)
    rows[0]["geometry"]["center"][0] = 44
    scan(scene.db, rows)
    for row in rows:
        scene.circle(row["handle"], *row["geometry"]["center"][:2], r=4.5)
    args = dict(spec=TARGET, patch=PATCH, **identity)
    wire("compile_cad_workflow", success=False, **{**args, "patch": {"update_fields": ["hole_diameter"]}})
    full = wire("compile_cad_workflow", **args)["data"]["plan"]
    short = wire("compile_cad_workflow", compact=True, **args)["data"]["plan"]
    assert set(short) == {"workflow_ref"}
    assert wire("validate_cad_plan", plan=short)["data"]["plan"] == short
    before = wire("dry_run_cad_plan", plan=short)["data"]
    assert before == wire("dry_run_cad_plan", plan=full)["data"]
    assert before["patch"]["update_fields"] == ["hole_diameter"]
    assert before["patch"]["differences"][0]["field"] == "center"
    assert not scene.writes
    wire("execute_cad_plan", plan=short, allow_modify=True, request_id="patch", validate_after_plan=False)
    assert len(scene.writes) == 2 and scene.writes[0] == ("scale", "A1", [44, 0, 0], 10/9)
    assert scene.entities["A1"].Center == [44, 0, 0] and scene.entities["A1"].Radius == 5
    assert not server.execute_cad_plan(None, short, True, request_id="other")["ok"]
    assert len(scene.writes) == 2


def test_snapshot_normal_numeric_representation_and_legacy_digest(cad_cache):
    import hashlib
    import json

    db = cad_cache
    rows, identity = bind_design(db)
    observed, initial = workflow._observations(db, "0")
    old = hashlib.sha256(json.dumps(observed, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    workflow.check_design_snapshot({**initial, "fingerprint": old}, fresh=False, database=db)
    for row in rows:
        row["geometry"]["normal"] = [0.0, 0.0, 1.0]
    scan(db, rows)
    workflow.check_design_snapshot(initial, fresh=True, database=db)
    rows[0]["geometry"]["normal"] = [0, 0, -1]
    scan(db, rows)
    with pytest.raises(ValueError):
        workflow.check_design_snapshot(initial, fresh=True, database=db)
    assert compile_patch(db, identity)["ok"]
