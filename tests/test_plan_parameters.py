"""Bounded numeric CADPlan expressions, including guarded native length sources."""
from copy import deepcopy
from math import inf, nan

import pytest

from cad_samples import circle, ref, scan, wire
from src.cad_understanding import plan


def param(name):
    return {"param": name}


def expression(op, left, right):
    return {"op": op, "args": [left, right]}


def baffle(shell=800):
    return {
        "parameters": {"shell_diameter": shell, "clearance": 20},
        "derived": {
            "baffle_radius": expression("divide", param("baffle_diameter"), 2),
            "baffle_diameter": expression("subtract", param("shell_diameter"), param("clearance")),
        },
        "steps": [{"op": "draw_circle", "step_id": "baffle",
                   "args": {"center_x": 0, "center_y": 0, "radius": param("baffle_radius")}}],
    }


def preview(source):
    result = plan.dry_run_cad_plan(source)
    assert result["ok"], result
    return result["data"]


def execute(source, request_id="compute"):
    return plan.execute_cad_plan(source, allow_modify=True, request_id=request_id, validate_after_plan=False)


@pytest.mark.parametrize("size,diameter,radius", [(800, 780, 390), (900, 880, 440)])
def test_wire_preview_reservation_and_native_readback(native_drawing, size, diameter, radius):
    source = baffle(size)
    validated = wire("validate_cad_plan", plan=source)["data"]
    assert validated["plan"]["derived"] == source["derived"]
    data = wire("dry_run_cad_plan", plan=validated["plan"])["data"]
    report = data["parameter_report"]
    assert report == validated["parameter_report"]
    assert report["values"] == {**source["parameters"], "baffle_diameter": diameter, "baffle_radius": radius}
    assert report["dependencies"]["baffle_radius"] == ["baffle_diameter"]
    assert report["dependencies"]["baffle_diameter"] == ["clearance", "shell_diameter"]
    assert all(report["affected_steps"][name] == ["baffle"] for name in report["values"])
    assert data["steps"][0]["args"]["radius"] == radius and "geometry" not in data
    assert not execute(source)["ok"] and not execute(data["reviewed_plan"], None)["ok"]
    edited = deepcopy(data["reviewed_plan"])
    edited["parameters"]["shell_diameter"] += 1
    assert not execute(edited)["ok"] and not native_drawing.writes
    result = wire("execute_cad_plan", allow_modify=True, plan=data["reviewed_plan"], request_id="approved",
                  validate_after_plan=False)
    assert result["data"]["results"][0]["args"] == data["steps"][0]["args"]
    assert native_drawing.writes == [("draw_circle", [0, 0, 0], radius)]
    assert native_drawing.doc.HandleToObject.called
    assert not execute(data["reviewed_plan"], "approved")["ok"] and len(native_drawing.writes) == 1


def test_order_shared_inputs_legacy_substitution_and_metadata(native_drawing):
    source = baffle()
    source["variables"] = {"x": 12}
    source["steps"][0]["args"]["center_x"] = "$x"
    source["steps"][0]["save_as"] = "$new"
    source["steps"][0]["metadata"] = {"radius": param("this_is_not_executable")}
    source["steps"].extend([
        {"step_id": "next", "op": "draw_line", "depends_on": ["baffle"],
         "args": {"start_x": 0, "start_y": 0, "end_x": param("clearance"), "end_y": "$x"}},
        {"op": "move_entity", "args": {"handle": "$new", "from_point": [12, 0], "to_point": [0, 0]}},
    ])
    original = deepcopy(source)
    first = preview(source)
    assert source == original
    for key in ("parameters", "derived"):
        source[key] = dict(reversed(source[key].items()))
    second = preview(source)
    assert first == second
    assert first["parameter_report"]["affected_steps"]["clearance"] == ["baffle", "next"]
    assert first["parameter_report"]["affected_steps"]["shell_diameter"] == ["baffle"]
    assert first["dependency_graph"][-1]["depends_on"] == ["baffle"]
    assert execute(first["reviewed_plan"])["ok"]
    assert native_drawing.writes == [("draw_circle", [12, 0, 0], 390), ("draw_line", [0, 0, 0], [20, 12, 0]),
                                     ("move", "F1", [12, 0, 0], [0, 0, 0])]


@pytest.mark.parametrize("attr,value,path", [
    ("parameters", None, "parameters"), ("derived", [], "derived"),
    ("parameters", {"shell_diameter": True, "clearance": 1}, "parameters.shell_diameter"),
    ("parameters", {"shell_diameter": nan, "clearance": 1}, "parameters.shell_diameter"),
    ("parameters", {"shell_diameter": inf, "clearance": 1}, "parameters.shell_diameter"),
    ("parameters", {"invalid.key": 3}, "parameters"),
    ("parameters", {"shell_diameter": "$r"}, "parameters.shell_diameter"),
    ("parameters", {"shell_diameter": 10**500}, "parameters.shell_diameter"),
    ("parameters", {"baffle_radius": 1}, "derived.baffle_radius"),
    ("derived", {"baffle_radius": "eval(1)"}, "derived.baffle_radius"),
    ("derived", {"baffle_radius": {"op": "add", "args": [True, 2]}}, "derived.baffle_radius.args[0]"),
    ("derived", {"baffle_radius": expression("subtract", 2, 3)}, "steps[0].args.radius"),
    ("derived", {"baffle_radius": expression("multiply", 1e9, 2)}, "derived.baffle_radius"),
    ("derived", {"baffle_radius": expression("divide", 0, -0.0)}, "derived.baffle_radius"),
    ("derived", {"baffle_radius": expression("pow", 2, 2)}, "derived.baffle_radius"),
    ("derived", {"baffle_radius": {"op": [], "args": [1, 2]}}, "derived.baffle_radius"),
    ("derived", {"baffle_radius": {"op": "add", "args": [1, 2, 3]}}, "derived.baffle_radius"),
    ("derived", {"baffle_radius": {"param": "clearance", "extra": 1}}, "derived.baffle_radius"),
    ("derived", {"baffle_radius": param("unknown")}, "derived.baffle_radius"),
    ("derived", {"baffle_radius": param("baffle_radius")}, "derived.baffle_radius"),
    ("derived", {"baffle_radius": param("r"), "r": param("baffle_radius")}, "derived."),
    ("variables", {"clearance": 3}, "parameters.clearance"),
    ("bindings", {"shell_diameter": "A1"}, "parameters.shell_diameter"),
    ("units", "degree", "units"),
])
def test_reject_with_located_error_before_any_write(native_drawing, attr, value, path):
    source = {**baffle(), attr: value}
    rejected = execute(source)
    assert not rejected["ok"] and rejected["data"]["errors"][0]["path"].startswith(path), rejected
    assert not native_drawing.writes and not native_drawing.doc.StartUndoMark.called


def test_only_explicit_number_slots_and_no_implicit_evaluation(native_drawing):
    for arg in ({"radius": {"param": []}}, {"radius": param("x")}, {"radius": expression("add", 1, 1)},
                {"radius": {"param": "clearance", "op": "bad"}}, {"layer": param("clearance")}):
        source = baffle()
        source["steps"][0]["args"].update(arg)
        assert not execute(source)["ok"]
    source = baffle()
    source["steps"][0]["save_as"] = "$baffle_radius"
    assert not execute(source)["ok"]
    assert not execute({"steps": baffle()["steps"]})["ok"]
    assert not execute({**baffle(), "steps": [{"op": "rotate_entity", "args": {
        "handle": "A1", "base_point": [0, 0], "rotation_angle": param("clearance")}}]})["ok"]
    old = {"variables": {"radius": 7}, "steps": [{"op": "draw_circle", "args": {
        "center_x": 0, "center_y": 0, "radius": "$radius"}, "metadata": {"param": "unknown"}}]}
    assert preview(old)["steps"][0]["args"]["radius"] == 7 and "parameter_report" not in preview(old)
    assert not native_drawing.writes


def test_depth_definitions_and_arithmetic_budgets(cad_cache):
    source = baffle()
    tree = 1
    for _ in range(16):
        tree = expression("add", tree, 1)
    source["derived"] = {"baffle_radius": tree}
    assert preview(source)["steps"][0]["args"]["radius"] == 17
    source["derived"]["baffle_radius"] = expression("add", tree, 1)
    assert not plan.validate_cad_plan(source)["ok"]
    source = baffle()
    source["parameters"].update({f"p{i}": 1 for i in range(124)})
    assert preview(source)["steps"][0]["args"]["radius"] == 390
    source["parameters"]["q"] = 1
    assert not plan.validate_cad_plan(source)["ok"]
    source = baffle()
    source["derived"] = {"baffle_radius": tree, **{f"d{i}": tree for i in range(9)}}
    assert preview(source)["steps"][0]["args"]["radius"] == 17
    source["derived"]["extra"] = expression("add", 1, 1)
    assert not plan.validate_cad_plan(source)["ok"]
    assert not plan.validate_cad_plan(baffle(1_000_000_001))["ok"]
    assert preview(baffle(1_000_000_000))["steps"][0]["args"]["radius"] == 499_999_990


@pytest.mark.parametrize("scale", [-1, 0, 1e-7, 1e7, 1e-6, 1e6])
def test_scale_bounds(cad_cache, scale):
    source = {"parameters": {"factor": scale}, "steps": [{"op": "scale_entity", "args": {
        "handle": "A1", "base_point": [0, 0], "scale": param("factor")}}]}
    assert plan.validate_cad_plan(source)["ok"] is (1e-6 <= scale <= 1e6)


def from_radius(scene):
    scene.circle()
    scan(scene.db, [circle()])
    source = baffle()
    source["geometry_refs"] = {"r": ref(scene.db, "C1", "radius")}
    source["derived"] = {"diameter": expression("multiply", {"geometry": "r"}, 2),
                         "baffle_radius": expression("add", param("diameter"), 1)}
    return source


@pytest.mark.parametrize("change", ["same", "radius", "rescan", "prior_edit", "name", "point", "length_scale"])
def test_length_source_is_guarded_before_writes(native_drawing, change):
    scene = native_drawing
    source = from_radius(scene)
    if change == "prior_edit":
        source["steps"].insert(0, {"op": "scale_entity", "args": {
            "handle": "C1", "base_point": [30, 40], "scale": 2}})
    if change == "name":
        source["parameters"]["r"] = 2
    if change == "point":
        source["geometry_refs"]["r"]["snap"] = "center"
    if change == "length_scale":
        source["steps"].append({"op": "scale_entity", "args": {
            "handle": "B2", "base_point": [0, 0], "scale": param("diameter")}})
    if change in ("prior_edit", "name", "point", "length_scale"):
        assert not plan.validate_cad_plan(source)["ok"] and not scene.writes
        return
    data = wire("dry_run_cad_plan", plan=source)["data"]
    assert data["steps"][0]["read_handles"] == ["C1"]
    assert data["parameter_report"]["geometry_reads"]["baffle_radius"] == ["r"]
    if change == "radius":
        scene.entities["C1"].Radius += 1
    if change == "rescan":
        scan(scene.db, [circle(r=6)])
    result = execute(data["reviewed_plan"])
    assert result["ok"] is (change == "same"), result
    assert scene.writes == ([("draw_circle", [0, 0, 0], 11)] if change == "same" else [])


def test_definition_node_and_use_boundaries(cad_cache):
    # 100 parameters + 10 expressions with 29 nodes + 10 leaves = 400 nodes.
    source = baffle()
    source["parameters"].update({f"n{i}": i for i in range(98)})
    tree = 1
    for _ in range(14):
        tree = expression("add", tree, 1)
    source["derived"] = {"baffle_radius": tree, **{f"d{i}": tree for i in range(9)},
                         **{f"k{i}": param("clearance") for i in range(10)}}
    assert preview(source)["parameter_report"]["values"]["baffle_radius"] == 15
    source["derived"]["extra"] = param("clearance")
    assert not plan.validate_cad_plan(source)["ok"]
    source = baffle()
    source["steps"] = [{"op": "draw_line", "args": {key: param("clearance") for key in
                        ("start_x", "start_y", "end_x", "end_y")}} for _ in range(128)]
    for step in source["steps"]:
        step["args"]["end_x"] = param("shell_diameter")
    assert len(preview(source)["steps"]) == 128
    source["steps"].append(source["steps"][0])
    assert not plan.validate_cad_plan(source)["ok"]


def test_verified_ratio_and_mismatched_units(native_drawing):
    source = from_radius(native_drawing)
    source["steps"] = [{"op": "scale_entity", "args": {
        "handle": "C1", "base_point": [30, 40], "scale": param("ratio")}}]
    source["derived"]["ratio"] = expression("divide", param("diameter"), {"geometry": "r"})
    assert preview(source)["steps"][0]["args"]["scale"] == 2
    for op in ("multiply", "add", "subtract"):
        source["derived"]["ratio"] = expression(op, param("diameter"), {"geometry": "r"})
        assert not execute(source)["ok"] and not native_drawing.writes


def test_document_swap_and_late_numeric_input_change(native_drawing):
    scene = native_drawing
    approved = preview(baffle())["reviewed_plan"]
    original = scene.doc.FullName
    scene.doc.FullName = original + ".other.dwg"
    assert not execute(approved)["ok"] and not scene.writes
    scene.doc.FullName = original
    source = from_radius(scene)
    source["steps"].insert(0, {"op": "draw_line", "args": {"start_x": 2, "start_y": 0, "end_x": 4, "end_y": 0}})
    draw = scene.doc.ModelSpace.AddLine.side_effect

    def changed(*args):
        scene.entities["C1"].Radius = 12
        return draw(*args)

    scene.doc.ModelSpace.AddLine.side_effect = changed
    result = execute(preview(source)["reviewed_plan"])
    assert not result["ok"] and result["data"]["failed_step"]["step_id"] == "baffle"
    assert scene.writes == [("draw_line", [2, 0, 0], [4, 0, 0])]
