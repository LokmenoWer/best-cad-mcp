"""CADPlan preflight must reject invalid writes before opening any transaction."""

import inspect
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from src.cad_understanding import plan


def test_all_operations_reject_missing_and_unknown_arguments():
    dispatch = plan._tool_dispatch()
    assert set(dispatch) == plan.SAFE_PLAN_OPS
    for name, fn in dispatch.items():
        required = {p.name for p in inspect.signature(fn).parameters.values() if p.default is inspect.Parameter.empty}
        dry = plan.dry_run_cad_plan({"steps": [{"op": name, "args": {}}]})
        if required:
            assert not dry["ok"], name
            assert required <= {e["path"].split(".")[-1] for e in dry["data"]["errors"]}, name
        invalid = plan.validate_cad_plan({"steps": [{"op": name, "args": {"nonesuch": 4}}]})
        assert not invalid["ok"], name
        assert "steps[0].args.nonesuch" in {e["path"] for e in invalid["data"]["errors"]}


@pytest.mark.parametrize(
    ("op", "args"),
    [
        ("draw_circle", {"center_x": 2, "center_y": 1}),
        ("draw_line", {"start_x": 0, "start_y": 0, "end_x": 0, "end_y": 0}),
        ("draw_rectangle", {"x1": 0, "x2": 0, "y1": 1, "y2": 2}),
        ("draw_donut", {"center_x": 1, "center_y": 2, "inner_radius": 0, "outer_radius": 2}),
        ("offset_entity", {"handle": "A", "distance": 0}),
        ("mirror_entity", {"handle": "A", "line_start": [0, 3], "line_end": [0, 3, 0]}),
        ("array_rectangular", {"handle": "A", "rows": 1, "columns": 1, "row_spacing": 1, "column_spacing": 1}),
        ("draw_circle", {"center_x": 2, "center_y": 1, "radius": -2}),
        ("draw_circle", {"center_x": "1", "center_y": 1, "radius": 4}),
        ("draw_circle", {"center_x": 2, "center_y": True, "radius": 4}),
        ("draw_line", {"start_x": 0, "start_y": 1, "end_x": float("nan"), "end_y": 2}),
        ("move_entity", {"handle": "AC", "from_point": [0], "to_point": [0, 1]}),
        ("draw_polyline", {"points": [1, 2, 3, 4, 5]}),
        ("draw_spline", {"fit_points": [1, 2, 3, 4, 5, 6, 7]}),
        ("add_mleader", {"text": "cut", "points": [[1, 2], ["a", 4]]}),
        ("copy_entity", {"handle": "A1", "from_point": [0, 0, 0]}),
        ("delete_entities", {"handles": "A10"}),
        ("delete_entities", {"handles": [""]}),
        ("delete_entity", {"handle": ["AC", "AD"]}),
        ("set_entity_properties", {"handle": "A2"}),
        ("create_layer", {"name": "", "color": 10}),
    ],
)
def test_invalid_values_rejected_before_undo_or_dispatch(op, args, monkeypatch):
    begin = Mock()
    monkeypatch.setattr(plan, "_transaction_begin", begin)
    batch = {"steps": [{"op": "create_layer", "args": {"name": "test"}}, {"op": op, "args": args}]}
    result = plan.execute_cad_plan(batch, allow_modify=True)
    assert not result["ok"]
    assert result["data"]["errors"][0]["path"].startswith("steps[1].args")
    begin.assert_not_called()


@pytest.mark.parametrize(
    "bad",
    [
        {"steps": ["oops"]},
        {"steps": {}},
        {"variables": 1, "steps": []},
        {"steps": [{"op": "add_hatch", "depends_on": "step_1"}]},
        {"steps": [{"op": "add_hatch", "depends_on": ["step_1"]}]},
        {"steps": [{"op": "add_hatch", "postconditions": [42]}]},
        {"steps": [{"op": "add_hatch", "postconditions": [{"type": "nonexistent"}]}]},
        {"steps": [{"op": "add_hatch", "expect": True}]},
        {"steps": [{"op": "delete_entity", "args": {"handle": "A"}, "writes": False}]},
        {"steps": [{"op": "add_hatch", "save_as": "$h"}, {"op": "add_hatch", "save_as": "$h"}]},
        {
            "variables": {"r": -1},
            "steps": [{"op": "draw_circle", "args": {"center_x": 0, "center_y": 0, "radius": "$r"}}],
        },
    ],
)
def test_malformed_plans_return_path_errors(bad):
    result = plan.dry_run_cad_plan(bad)
    assert not result["ok"]
    assert result["data"]["errors"][0]["path"]


def test_ship_demo_plan_remains_valid():
    batch = json.loads((Path(__file__).parents[1] / "docs/artifacts/readme-real-cad/cadplan.json").read_text("utf-8"))
    result = plan.dry_run_cad_plan(batch)
    assert result["ok"], result["data"].get("errors")
    assert len(result["data"]["steps"]) == len(batch["steps"])


@pytest.mark.parametrize(
    "bad",
    [
        {"preconditions": [{"type": "radius", "target": "A", "value": 999}]},
        {"preserve": [{"target": "A", "properties": ["layer"]}]},
        {"postcondition": {"type": "exists", "target": "A"}},
        {"expect": {"entity_type": False}},
        {"postconditions": [{"type": "exists", "target": "A", "expected": False}]},
    ],
)
def test_guard_in_the_wrong_place_is_never_silently_ignored(bad):
    step = {"op": "scale_entity", "args": {"handle": "A", "base_point": [0, 0], "scale": 1.5}, **bad}
    result = plan.dry_run_cad_plan({"steps": [step]})
    assert not result["ok"] and result["data"]["errors"][0]["path"].startswith("steps[0]")


@pytest.mark.parametrize(
    "guard",
    [
        {"precondition": [{"type": "layer", "target": "A", "value": "hidden"}]},
        {"postconditions": [{"type": "exists", "target": "$not_known"}]},
        {"preserve": [{"target": "$future", "properties": ["layer"]}]},
        {"preserve": [{"target": "A", "properties": ["layer"], "tolerence": 1}]},
        {"preserve": [{"target": "A", "properties": ["layer"], "tolerance": -1}]},
        {"design_snapshot": {"drawing_id": "x"}},
    ],
)
def test_invalid_guards_fail_at_preflight(guard):
    batch = {"steps": [{"op": "create_layer", "args": {"name": "M-OUTLINE"}}], **guard}
    result = plan.dry_run_cad_plan(batch)
    assert not result["ok"] and result["data"]["errors"]


@pytest.mark.parametrize(
    ("op", "args"),
    [
        ("fillet_polyline", {"handle": "A", "radius": 2}),
        ("chamfer_polyline", {"handle": "A", "distance1": 2, "distance2": 3}),
    ],
)
def test_command_acknowledgement_cannot_be_captured_as_an_entity(op, args):
    step = {"op": op, "args": args}
    assert plan.validate_cad_plan({"steps": [step]})["ok"]
    assert not plan.validate_cad_plan({"steps": [{**step, "save_as": "$result"}]})["ok"]


def test_table_target_is_visible_in_preview():
    step = {"op": "edit_table_cell", "args": {"table_handle": "E1", "row": 0, "col": 0, "text": "Part"}}
    result = plan.dry_run_cad_plan({"steps": [step]})
    assert result["ok"] and result["data"]["steps"][0]["affected_handles"] == ["E1"]
