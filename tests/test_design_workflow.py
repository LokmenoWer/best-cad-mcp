"""Desired geometry, snapshot identity and the smallest safe native edit."""

import math

import pytest

from src.cad_database import CADDatabase
from src.cad_tools import query_tools
from src.cad_understanding import plan, workflow
from src.scan_state import ScanPage

BASE = {"center": [100, 80], "layer": "M-FLANGE"}
RING = {**BASE, "kind": "ring", "outer_diameter": 116, "bore_diameter": 40}
PATTERN = {**BASE, "kind": "bolt_circle", "count": 8, "pitch_diameter": 84, "hole_diameter": 9, "start_angle": 22.5}
FLANGE = {**RING, **PATTERN, "kind": "flange", "hub_diameter": 54}
GRID = {
    **BASE,
    "kind": "hole_grid",
    "rows": 2,
    "columns": 3,
    "row_spacing": 18,
    "column_spacing": 15,
    "hole_diameter": 6,
    "rotation": 90,
}


@pytest.fixture
def database(tmp_path, monkeypatch):
    db = CADDatabase(str(tmp_path / "design.db"))
    db.activate_drawing("test.dwg", str(tmp_path / "test.dwg"))
    monkeypatch.setattr(query_tools, "db", db)
    return db


def records(spec=FLANGE):
    """Construct native scan rows from creation arguments, independently of matching."""
    data = workflow.compile_cad_workflow(spec, mode="create")["data"]
    rows = []
    for i, step in enumerate(data["plan"]["steps"]):
        args = step["args"]
        rows.append(
            {
                "handle": f"A{i:X}",
                "type": "AcDbCircle",
                "layer": args["layer"],
                "geometry": {
                    "center": [args["center_x"], args["center_y"], 0.0],
                    "radius": args["radius"],
                    "normal": [0, 0, 1],
                },
            }
        )
    return rows


def publish(db, rows, *, more=0):
    n = len(rows)
    assert db.upsert_entities_batch(rows, scan=ScanPage(n + more, 0, n, n, {}, "replace")) == n


def reconcile(db, spec=FLANGE, bindings=None, binding_id=None):
    result = workflow.compile_cad_workflow(spec, bindings, database=db, binding_id=binding_id)
    assert result["ok"], result
    return result["data"]


@pytest.mark.parametrize(
    ("spec", "size"),
    [(RING, 2), (PATTERN, 8), (FLANGE, 11), (GRID, 6), ({**PATTERN, "count": 128, "pitch_diameter": 1000}, 128)],
)
def test_creation_is_deterministic_and_recompilation_is_empty(database, spec, size):
    publish(database, [])
    creation = reconcile(database, spec)
    assert creation == reconcile(database, spec)
    assert creation["feature_count"] == creation["step_count"] == size
    batch = creation["plan"]
    assert batch["design_snapshot"]["scan_id"] == database.get_scan_state()["scan_id"]
    assert len(batch["postconditions"]) == len(batch["bindings"]) == size
    assert all(step["op"] == "draw_circle" for step in batch["steps"])
    assert plan.dry_run_cad_plan(batch)["ok"]
    publish(database, records(spec)[::-1])
    complete = reconcile(database, spec)
    assert complete["status"] == "satisfied"
    assert complete["plan"] is None and complete["step_count"] == 0
    assert set(complete["bindings"]) == set(complete["changes"]["keep"]) == set(batch["bindings"])
    assert len(set(complete["bindings"].values())) == size


def test_grid_rotation_uses_shared_center_and_world_xy():
    actual = [r["geometry"]["center"] for r in records(GRID)]
    assert actual[0] == pytest.approx([109, 65, 0])
    assert actual[-1] == pytest.approx([91, 95, 0])
    assert [sum(values) / 6 for values in zip(*actual)] == pytest.approx([100, 80, 0])


def test_flange_dimensions_translate_to_pitch_radius_and_angle():
    rims, bore, hub, first, *rest = records()
    assert [r["geometry"]["radius"] for r in (rims, bore, hub, first)] == [58, 20, 27, 4.5]
    for i, hole in enumerate([first, *rest]):
        x, y, z = hole["geometry"]["center"]
        assert math.hypot(x - 100, y - 80) == pytest.approx(42)
        assert math.degrees(math.atan2(y - 80, x - 100)) % 360 == pytest.approx(22.5 + 45 * i)
        assert z == 0


def test_parameter_change_requires_identity_and_edits_exactly_eight_handles(database):
    publish(database, records())
    original = reconcile(database)
    handles = original["bindings"]
    enlarged = {**FLANGE, "hole_diameter": 10}
    assert not workflow.compile_cad_workflow(enlarged, database=database)["ok"]
    assert not workflow.compile_cad_workflow(enlarged, handles, database=database)["ok"]
    delta = reconcile(database, enlarged, bindings=handles, binding_id=original["binding_id"])
    assert delta["step_count"] == 8
    assert set(delta["changes"]["keep"]) == {"rim", "hub", "bore"}
    batch = delta["plan"]
    assert len(batch["preconditions"]) == len(batch["postconditions"]) == 11
    assert batch["bindings"] == handles
    for i, step in enumerate(batch["steps"]):
        assert step["op"] == "scale_entity"
        assert step["args"]["handle"] == handles[f"hole_{i + 1:03d}"]
        assert step["args"]["scale"] == pytest.approx(10 / 9)
        assert step["args"]["base_point"] == records()[3 + i]["geometry"]["center"]


def test_changed_grid_updates_positions_before_sizes(database):
    publish(database, records(GRID))
    original = reconcile(database, GRID)
    delta = reconcile(
        database, {**GRID, "rotation": 15, "hole_diameter": 8}, original["bindings"], original["binding_id"]
    )
    preview = plan.dry_run_cad_plan(delta["plan"])["data"]
    assert len(preview["dependency_graph"]) == 12
    for index in range(0, 12, 2):
        move, scale = preview["steps"][index : index + 2]
        assert (move["op"], scale["op"]) == ("move_entity", "scale_entity")
        assert move["args"]["to_point"] == scale["args"]["base_point"]
        assert preview["dependency_graph"][index + 1]["depends_on"] == [move["step_id"]]


def test_only_missing_features_are_added_when_others_are_exact(database):
    rows = records()
    publish(database, rows[:-1] + [{**rows[-1], "layer": "OTHER"}])
    data = reconcile(database)
    assert data["step_count"] == 1
    assert data["changes"]["create"] == ["hole_008"]
    assert len(data["plan"]["preconditions"]) == 10


def test_coincident_entities_require_explicit_identity(database):
    rows = records(RING)
    publish(database, rows + [{**rows[0], "handle": "B2"}])
    blocked = workflow.compile_cad_workflow(RING, database=database)
    assert not blocked["ok"] and "Ambiguous" in blocked["message"]
    data = reconcile(database, RING, {"rim": " b2 "})
    assert data["bindings"] == {"rim": "B2", "bore": "A1"} and data["plan"] is None


@pytest.mark.parametrize("bindings", [{"bore": "EE"}, {"rim": "A0", "bore": "a0"}, {"removed": "A1"}, {"rim": None}])
def test_nonexistent_duplicate_or_removed_binding_never_compiles(database, bindings):
    publish(database, records(RING))
    failure = workflow.compile_cad_workflow(RING, bindings, database=database)
    assert not failure["ok"] and failure["data"]["status"] == "blocked"


@pytest.mark.parametrize(
    "options",
    [
        {"kind": "custom"},
        {"hub_diameter": 40},
        {"outer_diameter": 93},
        {"hole_diameter": 31},
        {"count": 1},
        {"count": 129},
        {"count": True},
        {"count": "8"},
        {"hole_diameter": 0},
        {"bore_diameter": float("nan")},
        {"pitch_diameter": float("inf")},
        {"layer": " "},
        {"center": [0, 0, 0]},
        {"center": [1]},
        {"center": [False, 10]},
        {"unknown": 4},
    ],
)
def test_invalid_spec_blocked_offline(options):
    assert not workflow.compile_cad_workflow({**FLANGE, **options}, mode="create")["ok"]


@pytest.mark.parametrize(
    "spec",
    [
        {**RING, "bore_diameter": 116},
        {**RING, "bore_diameter": 1e-7},
        {**PATTERN, "count": 64},
        {**GRID, "row_spacing": 6},
        {**GRID, "columns": 1, "rows": 1},
        {**GRID, "rows": 43},
    ],
)
def test_overlapping_or_unmeasurable_features_blocked(spec):
    assert not workflow.compile_cad_workflow(spec, mode="create")["ok"]


def test_explicit_create_ignores_cache_but_cannot_accept_bindings(database):
    assert not workflow.compile_cad_workflow(RING, database=database)["ok"]
    created = workflow.compile_cad_workflow(RING, mode="create", database=database)
    assert created["ok"] and created["warnings"] and created["data"]["plan"]["design_snapshot"] is None
    assert not workflow.compile_cad_workflow(RING, {"rim": "A"}, mode="create")["ok"]


def test_stale_missing_geometry_and_partial_scans_refuse_reconciliation(database):
    rows = records()
    publish(database, rows[:5], more=6)
    assert not workflow.compile_cad_workflow(FLANGE, database=database)["ok"]
    publish(database, rows)
    database.mark_scan_stale()
    assert not workflow.compile_cad_workflow(FLANGE, database=database)["ok"]
    publish(database, [{**rows[0], "geometry": {}}])
    assert not workflow.compile_cad_workflow(FLANGE, database=database)["ok"]


def test_snapshot_checks_revision_then_fresh_geometry_and_drawing(database, tmp_path):
    rows = records(RING)
    publish(database, rows)
    snapshot = reconcile(database, FLANGE)["plan"]["design_snapshot"]
    workflow.check_design_snapshot(snapshot, fresh=False)
    publish(database, rows[::-1])
    with pytest.raises(ValueError, match="Recompile"):
        workflow.check_design_snapshot(snapshot, fresh=False)
    workflow.check_design_snapshot(snapshot, fresh=True)
    publish(database, [rows[0]])
    with pytest.raises(ValueError, match="Recompile"):
        workflow.check_design_snapshot(snapshot, fresh=True)
    database.activate_drawing("other.dwg", str(tmp_path / "other.dwg"))
    publish(database, rows)
    with pytest.raises(ValueError, match="Recompile"):
        workflow.check_design_snapshot(snapshot, fresh=True)


@pytest.mark.parametrize(
    "geometry",
    [
        {"normal": [1, 0, 0]},
        {"normal": [0, 0, 0.4]},
        {"normal": None},
        {"center": [100, 80, 9]},
    ],
)
def test_tilted_unknown_or_elevated_circles_are_not_xy_features(database, geometry):
    rows = records(RING)
    rows[0]["geometry"].update(geometry)
    publish(database, rows)
    assert not workflow.compile_cad_workflow(RING, database=database)["ok"]


def test_reversed_normal_can_be_kept_but_cannot_be_silently_flipped(database):
    rows = records(RING)
    rows[0]["geometry"]["normal"] = [0, 0, -1]
    publish(database, rows)
    data = reconcile(database, RING)
    result = reconcile(database, {**RING, "outer_diameter": 120}, data["bindings"], data["binding_id"])
    assert result["plan"]["postconditions"][0]["value"]["normal"] == [0, 0, -1]


def test_old_scan_without_normals_requires_refresh(database):
    rows = records(RING)
    del rows[0]["geometry"]["normal"]
    publish(database, rows)
    error = workflow.compile_cad_workflow(RING, database=database)
    assert not error["ok"] and "standard" in error["message"]


def test_cross_drawing_handle_reuse_is_blocked_even_when_scans_are_identical(database, tmp_path):
    rows = records(RING)
    publish(database, rows)
    data = reconcile(database, RING)
    database.activate_drawing("unrelated.dwg", str(tmp_path / "unrelated.dwg"))
    publish(database, rows)
    other = reconcile(database, RING)
    assert data["bindings"] == other["bindings"]
    assert data["binding_id"] != other["binding_id"]
    blocked = workflow.compile_cad_workflow(
        {**RING, "center": [1, 2]}, data["bindings"], database=database, binding_id=data["binding_id"]
    )
    assert not blocked["ok"] and "different drawing" in blocked["message"]


def test_reordered_map_is_valid_but_role_swaps_invalidate_identity(database):
    publish(database, records(RING))
    data = reconcile(database, RING)
    changed = {**RING, "center": [1, 2]}
    reordered = dict(reversed(list(data["bindings"].items())))
    assert reconcile(database, changed, reordered, data["binding_id"])["step_count"] == 2
    swapped = dict(zip(data["bindings"], reordered.values()))
    assert not workflow.compile_cad_workflow(changed, swapped, database=database, binding_id=data["binding_id"])["ok"]


def test_occupied_edit_target_never_creates_a_duplicate(database):
    rows = records(RING) + [{**records({**RING, "outer_diameter": 120})[0], "handle": "D1"}]
    publish(database, rows)
    data = reconcile(database, RING)
    blocked = workflow.compile_cad_workflow(
        {**RING, "outer_diameter": 120}, data["bindings"], database=database, binding_id=data["binding_id"]
    )
    assert not blocked["ok"] and "already occupies" in blocked["message"]


def test_large_coordinates_with_lost_resolution_fail_before_drawing():
    result = workflow.compile_cad_workflow({**GRID, "center": [1e18, 1e18]}, mode="create")
    assert not result["ok"] and "precision" in result["message"]


def test_recompile_after_partial_completion_only_proposes_remaining_edits(database):
    rows = records()
    publish(database, rows)
    data = reconcile(database)
    for row in rows[3:7]:
        row["geometry"]["radius"] = 5
    publish(database, rows)
    resume = reconcile(database, {**FLANGE, "hole_diameter": 10}, data["bindings"], data["binding_id"])
    assert resume["step_count"] == 4
    assert resume["changes"]["update"] == [f"hole_{i:03d}" for i in range(5, 9)]
    assert not set(resume["changes"]["update"]) & set(resume["changes"]["keep"])


def test_server_exclusion_applies_to_nested_write_even_when_compiler_is_visible(monkeypatch):
    from src import server

    monkeypatch.setenv("CAD_MCP_TOOLS_EXCLUDE", "draw_circle")
    blocked = server.compile_cad_workflow(None, RING, mode="create")
    assert not blocked["ok"] and blocked["data"]["error_code"] == "operation_excluded"
