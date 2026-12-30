"""Compatibility samples for the original positional, JSON and CADPlan inputs."""
from inspect import signature

import pytest

from cad_samples import wire
from src import server


@pytest.mark.parametrize(("name", "args"), [
    ("draw_line", dict(start_x=1, start_y=2, end_x=3, end_y=4)),
    ("draw_circle", dict(center_x=10, center_y=8, radius=4)),
    ("move_entity", dict(handle="C1", from_point=[0, 0], to_point=[1, 1])),
    ("add_linear_dimension", dict(x1=0, y1=0, x2=10, y2=0, text_x=5, text_y=-4)),
    ("add_linear_dimension", dict(x1=0, y1=0, x2=10, y2=0, text_x=5, text_y=-4,
                                  feature_refs=[{"handle": "A", "snap": "start"}, {"handle": "B", "snap": "max"}])),
])
def test_native_signatures_and_legacy_steps(name, args):
    signature(getattr(server, name)).bind(None, **args)
    plan = {"steps": [{"op": name, "args": args}]}
    data = server.validate_cad_plan(None, plan)["data"]
    assert data["valid"] and data["plan"]["steps"] == plan["steps"]
    assert set(data["plan"]) == {
        "plan_id", "description", "units", "variables", "steps", "constraints", "preconditions", "postconditions",
        "preserve", "bindings", "design_snapshot", "risk_level", "requires_confirmation", "allow_dangerous",
    }
    assert wire("dry_run_cad_plan", plan=plan)["data"]["steps"][0]["args"] == args
    args["typo"] = 2
    assert not server.validate_cad_plan(None, plan)["ok"]


def test_old_variable_and_multi_handle_output_on_wire():
    plan = {"variables": {"source": "A1", "amount": 1}, "steps": [
        {"op": "offset_entity", "args": {"handle": "$source", "distance": "$amount"}, "save_as": "$copies"},
        {"op": "delete_entities", "args": {"handles": "$copies"}},
    ]}
    preview = wire("dry_run_cad_plan", plan=plan)["data"]
    assert preview["steps"][0]["args"] == {"handle": "A1", "distance": 1}
    assert preview["dependency_graph"][0]["output"] == "handles"
    assert preview["dependency_graph"][1]["depends_on"] == ["step_1"]
    wire("execute_cad_plan", success=False, plan=plan, allow_modify=False)


def test_arbitrary_scale_pivot_is_still_valid(native_drawing):
    scene = native_drawing
    obj = scene.circle(x=40)
    plan = {"steps": [{"op": "scale_entity",
                       "args": {"handle": "C1", "base_point": [30, 40, 0], "scale": 1.2}}]}
    assert wire("dry_run_cad_plan", plan=plan)["handles"] == ["C1"]
    assert not scene.writes
    wire("execute_cad_plan", plan=plan, allow_modify=True, validate_after_plan=False, request_id="manual")
    assert scene.writes == [("scale", "C1", [30, 40, 0], 1.2)]
    assert obj.Center == [42, 40, 0] and obj.Radius == 6
