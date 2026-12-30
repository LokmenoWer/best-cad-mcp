"""Explicitly reviewed reference plans through real SQLite, MCP, executor and COM adapter."""
from copy import deepcopy
import json
import math

import pytest

from cad_samples import circle, join_centers, line, polyline, ref, scan, wire
from src import server
from src.cad_understanding import plan, run_history


def preview(source):
    result = plan.dry_run_cad_plan(source)
    assert result["ok"], result
    return result["data"]


def execute(batch, request="run", **options):
    return plan.execute_cad_plan(batch, allow_modify=True, request_id=request, validate_after_plan=False, **options)


@pytest.mark.parametrize("validate", [True, False])
def test_two_centers_wire_preview_and_dispatch_match_manual_args(native_drawing, validate):
    scene = native_drawing
    source = join_centers(scene)
    validated = wire("validate_cad_plan", plan=source)["data"]["plan"]
    assert validated["geometry_refs"] == source["geometry_refs"] and validated["steps"] == source["steps"]
    assert not execute(validated)["ok"]
    data = wire("dry_run_cad_plan", plan=validated)["data"]
    expected = {"start_x": 0, "start_y": 0, "end_x": 20, "end_y": 10}
    assert data["steps"][0]["args"] == preview({"steps": [{"op": "draw_line", "args": expected}]})["steps"][0]["args"]
    assert data["steps"][0]["read_handles"] == ["A1", "B2"]
    assert data["steps"][0]["affected_handles"] == []
    assert data["geometry"]["units"] == "drawing_units" and data["geometry"]["results"]["a"]["value"] == [0, 0, 0]
    assert not scene.writes and not scene.doc.HandleToObject.called and not scene.doc.StartUndoMark.called
    reviewed = json.loads(json.dumps(data["reviewed_plan"]))
    assert reviewed == wire("validate_cad_plan", plan=reviewed)["data"]["plan"]
    assert not plan.execute_cad_plan(reviewed, allow_modify=True)["ok"]
    out = wire("execute_cad_plan", plan=reviewed, allow_modify=True, request_id="centers", validate_after_plan=validate)
    assert out["data"]["results"][0]["args"] == expected
    assert scene.writes == [("draw_line", [0, 0, 0], [20, 10, 0])]
    assert run_history.get_cad_plan_run(request_id="centers", database=scene.db)["data"]["run"]["status"] == "completed"
    wire("execute_cad_plan", success=False, plan=reviewed, allow_modify=True, request_id="centers")
    assert len(scene.writes) == 1


def test_intersection_circle_reuses_native_radius_and_future_output(native_drawing):
    scene = native_drawing
    db = scene.db
    segments = [line("A"), line("B", (3, -2, 0), (3, 6, 0))]
    for segment in segments:
        a, b = segment["geometry"].values()
        scene.add(segment["handle"], "AcDbLine", StartPoint=a, EndPoint=b, Length=math.dist(a, b))
    scene.circle()
    scan(db, [*segments, circle()])
    refs = {"a": ref(db, "A", "entity", "AcDbLine"), "b": ref(db, "B", "entity", "AcDbLine"),
            "p": ref(db, snap="intersection", kind=None, intersection=["a", "b"]), "r": ref(db, "C1", "radius")}
    batch = {"geometry_refs": refs, "steps": [
        {"op": "draw_circle", "ref_args": {"center": "p", "radius": "r"}, "save_as": "$created"},
        {"op": "move_entity", "args": {"handle": "$created", "from_point": [3, 0], "to_point": [4, 0]}},
    ]}
    data = preview(batch)
    assert data["steps"][0]["args"] == {"center_x": 3, "center_y": 0, "radius": 5}
    assert data["steps"][0]["read_handles"] == ["A", "B", "C1"]
    assert data["dependency_graph"][1]["depends_on"] == ["step_1"]
    result = execute(data["reviewed_plan"])
    assert result["ok"], result
    assert scene.writes == [("draw_circle", [3, 0, 0], 5), ("move", "F1", [3, 0, 0], [4, 0, 0])]
    assert scene.entities["F1"].Center == [4, 0, 0]


def test_confirmed_annotation_can_move_only_the_bound_target(native_drawing):
    scene = native_drawing
    db = scene.db
    batch = join_centers(scene)
    db.upsert_spatial_annotation("circle", annotation_id="memory", entity_handle="A1")
    batch["geometry_refs"]["target"] = ref(db, snap="entity", annotation_id="memory")
    batch["steps"] = [{"op": "move_entity", "ref_args": {"handle": "target", "from_point": "a", "to_point": "b"}}]
    data = preview(batch)
    assert data["steps"][0]["affected_handles"] == ["A1"]
    assert data["steps"][0]["read_handles"] == ["A1", "B2"]
    result = execute(data["reviewed_plan"])
    assert result["ok"], result
    assert scene.writes == [("move", "A1", [0, 0, 0], [20, 10, 0])]


@pytest.mark.parametrize("mutation", ["center", "radius", "normal", "type", "layer", "missing", "rescan", "other",
                                     "tamper", "step", "review", "wrong_thread", "exclude", "cache", "deny"])
def test_review_is_no_permission_or_substitution(native_drawing, monkeypatch, mutation):
    scene = native_drawing
    source = join_centers(scene)
    reviewed = preview(source)["reviewed_plan"]
    obj = scene.entities["B2"]
    if mutation == "center":
        obj.Center[0] += 1
    elif mutation == "radius":
        obj.Radius = 4
    elif mutation == "normal":
        obj.Normal = [0, 0, -1]
    elif mutation == "type":
        obj.ObjectName = "AcDbText"
    elif mutation == "layer":
        obj.Layer = "new"
    elif mutation == "missing":
        del scene.entities["B2"]
    elif mutation == "rescan":
        scan(scene.db, [circle("A1", 0, 0), circle("B2", 20, 10)])
    elif mutation == "other":
        scene.doc.Name, scene.doc.FullName = "b.dwg", "b.dwg"
    elif mutation == "tamper":
        reviewed["geometry_refs"]["b"]["snap"] = "max"
        reviewed["geometry_refs"]["b"]["axis"] = [1, 0]
    elif mutation == "step":
        reviewed["steps"][0]["args"]["layer"] = "unreviewed"
    elif mutation == "review":
        reviewed["review"] = "forged"
    elif mutation == "wrong_thread":
        scene.db.configure_context(thread_id="other")
    elif mutation == "exclude":
        monkeypatch.setenv("CAD_MCP_TOOLS_EXCLUDE", "draw_line")
        assert not server.dry_run_cad_plan(None, source)["ok"]
    elif mutation == "cache":
        scene.db.mark_scan_stale()
    wire("execute_cad_plan", success=False, plan=reviewed, allow_modify=mutation != "deny",
         request_id="decline", validate_after_plan=False)
    assert not scene.writes and not scene.doc.StartUndoMark.called


@pytest.mark.parametrize("invalid", [
    {"start": None}, {"start": "unknown"}, {"radius": "a"}, {"args.start_x": "a"}, {}, None,
])
def test_reject_unknown_or_null_slots_without_writes(native_drawing, invalid):
    source = join_centers(native_drawing)
    source["steps"][0]["ref_args"] = invalid
    rejected = execute(source)
    assert not rejected["ok"] and rejected["data"]["errors"]
    assert not native_drawing.writes


def test_reject_conflicts_wrong_dimensions_and_disallowed_ops(native_drawing):
    scene = native_drawing
    batch = join_centers(scene)
    cases = [
        {"op": "draw_line", "args": {"start_z": 0}, "ref_args": {"start": "a", "end": "b"}},
        {"op": "draw_circle", "args": {"center_x": 0, "center_y": 0}, "ref_args": {"radius": "b"}},
        {"op": "scale_entity", "args": {"handle": "A1", "scale": 2}, "ref_args": {"base_point": "a"}},
        {"op": "send_command", "ref_args": {"command": "b"}},
    ]
    for step in cases:
        assert not plan.validate_cad_plan({**batch, "steps": [step]})["ok"]
    assert not plan.validate_cad_plan({**batch, "units": "mm"})["ok"]
    assert not server.dry_run_cad_plan(None, {**batch, "workflow_ref": "bad"})["ok"]
    assert not plan.validate_cad_plan({"steps": batch["steps"]})["ok"]
    assert not scene.writes


def test_prior_mutations_through_variables_and_aliases_block_source_but_copies_do_not(native_drawing):
    batch = join_centers(native_drawing)
    batch["variables"] = {"old": "a1"}
    copy = {"op": "copy_entity", "args": {"handle": "$old"}, "save_as": "$copy"}
    change = {"op": "move_entity", "args": {"handle": "$old", "from_point": [0, 0], "to_point": [1, 1]},
              "save_as": "$moved"}
    remove = {"op": "delete_entity", "args": {"handle": "$moved"}}
    for prior in ([change], [change, remove], [{"op": "delete_entities", "args": {"handles": ["$old"]}}]):
        result = plan.validate_cad_plan({**batch, "steps": prior+batch["steps"]})
        assert not result["ok"] and result["data"]["errors"]
    valid = {**batch, "steps": [copy, {**remove, "args": {"handle": "$copy"}}, *batch["steps"]]}
    assert preview(valid)["steps"][-1]["read_handles"] == ["A1", "B2"]
    assert not native_drawing.writes


def test_late_external_change_stops_before_second_write(native_drawing):
    scene = native_drawing
    source = join_centers(scene)
    source["steps"].insert(0, {"op": "draw_circle", "args": {"center_x": 0, "center_y": 3, "radius": 1}})
    draw = scene.doc.ModelSpace.AddCircle.side_effect

    def disturbed(*args):
        scene.entities["B2"].Center[0] += 5
        return draw(*args)

    scene.doc.ModelSpace.AddCircle.side_effect = disturbed
    result = execute(preview(source)["reviewed_plan"])
    assert not result["ok"] and result["data"]["failed_step"]["step_id"] == "join"
    assert len(scene.writes) == 1 and result["data"]["rollback_status"]["ok"]


def test_mixed_native_and_reference_slots_and_missing_revision(native_drawing):
    scene = native_drawing
    batch = join_centers(scene)
    batch["steps"] = [{"op": "draw_line", "args": {"end_x": 4, "end_y": 7}, "ref_args": {"start": "a"}}]
    del batch["geometry_refs"]["b"]
    assert preview(batch)["steps"][0]["args"] == {"start_x": 0, "start_y": 0, "end_x": 4, "end_y": 7}
    batch["geometry_refs"]["a"]["scan_id"] = "old"
    rejected = plan.dry_run_cad_plan(batch)
    assert not rejected["ok"] and rejected["data"]["geometry"]["results"]["a"]["status"] == "stale"
    assert not scene.writes


def test_dimension_projection_and_verified_native_readback(native_drawing):
    scene = native_drawing
    db = scene.db
    segment = line("A", (1, 2, 0), (4, 2, 0))
    arc = {**circle("B", x=9, y=5, r=2), "type": "AcDbArc"}
    arc["geometry"].update(start_angle=270, end_angle=90, angle_unit="degree")
    scan(db, [segment, arc])
    scene.add("A", "AcDbLine", StartPoint=[1, 2, 0], EndPoint=[4, 2, 0], Length=3)
    scene.add("B", "AcDbArc", Center=[9, 5, 0], Radius=2, Normal=[0, 0, 1],
              StartAngle=1.5*math.pi, EndAngle=math.pi/2)

    def dimension(a, b, text):
        scene.writes.append(("dimension", list(a), list(b), list(text)))
        return scene.add("D1", "AcDbAlignedDimension", ExtLine1Point=a, ExtLine2Point=b, TextPosition=text,
                         TextOverride="", TextMovement=0, LinearScaleFactor=1, Measurement=math.dist(a, b))

    scene.doc.ModelSpace.AddDimAligned.side_effect = dimension
    batch = {"geometry_refs": {"a": ref(db, "A", "start", "AcDbLine"), "b": ref(db, "B", "max", "AcDbArc", axis=[1, 0])},
             "steps": [{"op": "add_linear_dimension", "args": {},
                        "ref_args": {"first": "a", "second": "b", "axis": [1, 0], "offset": -4}}]}
    data = preview(batch)
    assert data["steps"][0]["args"]["feature_refs"] == [{"handle": "A", "snap": "start"}, {"handle": "B", "snap": "max"}]
    assert not data["steps"][0]["affected_handles"]
    for invalid in ({"axis": [0, 1]}, {"offset": False}, {"first": "b"}, {"offset": 0}):
        bad = deepcopy(batch)
        bad["steps"][0]["ref_args"].update(invalid)
        assert not plan.dry_run_cad_plan(bad)["ok"]
    result = execute(data["reviewed_plan"])
    assert result["ok"], result
    assert scene.writes == [("dimension", [1, 2, 0], [11, 2, 0], [6, -2, 0])]


def test_renumbered_annotation_has_no_executable_value(cad_cache):
    db = cad_cache
    scan(db, [polyline()])
    db.upsert_spatial_annotation("top", "primitive", "mark", entity_handle="A1", primitive_key="e2")
    scan(db, [polyline([[0, 0], [5, 0], [10, 0], [10, 10], [0, 10]])])
    batch = {"geometry_refs": {"a": ref(db, snap="start", kind="AcDbPolyline", annotation_id="mark")},
             "steps": [{"op": "draw_line", "args": {"end_x": 3, "end_y": 5}, "ref_args": {"start": "a"}}]}
    rejected = plan.dry_run_cad_plan(batch)
    assert not rejected["ok"] and rejected["data"]["geometry"]["results"]["a"]["status"] == "rebound"


def test_primitive_endpoint_is_checked_against_real_native_vertices(native_drawing):
    scene = native_drawing
    obj = scene.add("A1", "AcDbPolyline", Length=40, Coordinates=[0, 0, 10, 0, 10, 10, 0, 10],
                    Normal=[0, 0, 1], Elevation=0, GetBulge=lambda i: 0, Closed=True)
    db = scene.db
    scan(db, [polyline()])
    source = {"geometry_refs": {"top": ref(db, "A1", "start", "AcDbPolyline", primitive_key="e2")},
              "steps": [{"op": "draw_line", "args": {"end_x": 5, "end_y": 1}, "ref_args": {"start": "top"}}]}
    reviewed = preview(source)["reviewed_plan"]
    obj.Coordinates[4] = 12
    assert not execute(reviewed)["ok"] and not scene.writes
    obj.Coordinates[4] = 10
    assert execute(reviewed, "new")["ok"]
    assert scene.writes == [("draw_line", [10, 10, 0], [5, 1, 0])]


def test_new_output_requires_native_readback(native_drawing):
    scene = native_drawing
    batch = join_centers(scene)
    create = scene.doc.ModelSpace.AddLine.side_effect
    scene.doc.ModelSpace.AddLine.side_effect = lambda a, b: create(a, [99, 0, 0])
    result = execute(preview(batch)["reviewed_plan"])
    assert not result["ok"] and result["data"]["phase"] == "readback"
    assert result["data"]["rollback_status"]["ok"] and len(scene.writes) == 1


def test_dimension_can_mix_exact_origin_with_a_measured_offset(native_drawing):
    scene = native_drawing
    batch = join_centers(scene)
    batch["geometry_refs"]["b"]["snap"] = "radius"
    batch["steps"] = [{"op": "add_linear_dimension", "args": {"x2": 10, "y2": 0},
                       "ref_args": {"first": "a", "axis": [1, 0], "offset": "b"}}]
    data = preview(batch)
    assert data["steps"][0]["read_handles"] == ["A1", "B2"]
    args = data["steps"][0]["args"]
    assert args["text_y"] == 5 and args["text_x"] == 5 and "feature_refs" not in args
    assert not scene.writes
    batch["steps"][0]["args"]["y2"] = 1
    assert not plan.dry_run_cad_plan(batch)["ok"]


def test_plan_exclusions_apply_to_both_internal_paths(native_drawing, monkeypatch):
    batch = join_centers(native_drawing)
    manual = {"steps": [{"op": "draw_line", "args": {"start_x": 0, "start_y": 0, "end_x": 20, "end_y": 10}}]}
    monkeypatch.setenv("CAD_MCP_TOOLS_INCLUDE", "draw_line")
    monkeypatch.setenv("CAD_MCP_TOOLS_EXCLUDE", "draw_line")
    for source in [manual, batch]:
        assert plan.validate_cad_plan(source)["data"]["error_code"] == "operation_excluded"
        assert not execute(source)["ok"]
    assert not native_drawing.writes


def test_unreviewed_input_remains_unchanged_and_different_picks_change_review(native_drawing):
    scene = native_drawing
    source = join_centers(scene)
    before = deepcopy(source)
    reviewed = preview(source)["reviewed_plan"]
    assert source == before and preview(source)["reviewed_plan"] == reviewed
    renamed = deepcopy(source)
    renamed["geometry_refs"]["a"].update(snap="max", axis=[1, 0])
    assert preview(renamed)["reviewed_plan"]["review"] != reviewed["review"]
    renamed["review"] = reviewed["review"]
    assert not execute(renamed)["ok"] and not scene.writes
