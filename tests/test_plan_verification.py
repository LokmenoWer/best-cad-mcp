"""End-to-end plan checks with an in-memory AutoCAD model and real SQLite."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.cad_controller import CADController
from src.cad_database import CADDatabase
from src.cad_tools import drawing_tools, file_tools, query_tools
from src.cad_understanding import plan


def line(length=5):
    return {"op": "draw_line", "args": {"start_x": 0, "start_y": 0, "end_x": length, "end_y": 0}}


@pytest.fixture
def drawing(tmp_path, monkeypatch):
    controller = object.__new__(CADController)
    controller._initialized = False
    controller.__init__()
    db = CADDatabase(str(tmp_path / "temporary.db"))
    document = MagicMock(Name="test.dwg", FullName=str(tmp_path / "test.dwg"))
    controller.doc = document
    controller.acad = SimpleNamespace(Documents=SimpleNamespace(Count=1), ActiveDocument=document)
    records = []
    events = []

    def add(start, end):
        events.append("write")
        entity = SimpleNamespace(
            Handle=f"{len(records) + 1:X}",
            Layer="0",
            ObjectName="AcDbLine",
            Length=float(end[0]),
            StartPoint=list(start),
            EndPoint=list(end),
        )
        records.append(entity)
        document.ModelSpace.Count = len(records)
        return entity

    document.ModelSpace.Count = 0
    document.ModelSpace.Item.side_effect = lambda i: records[i]
    document.ModelSpace.AddLine.side_effect = add
    document.HandleToObject.side_effect = lambda h: records[int(h, 16) - 1]
    document.StartUndoMark.side_effect = lambda: events.append("begin")
    document.EndUndoMark.side_effect = lambda: events.append("end")
    document.SendCommand.side_effect = lambda cmd: events.append(cmd.strip())
    for module in (query_tools, file_tools, drawing_tools):
        monkeypatch.setattr(module, "ctrl", controller)
        monkeypatch.setattr(module, "db", db)
    monkeypatch.setattr("src.cad_controller.win32com.client.Dispatch", lambda e: e)
    monkeypatch.setattr("src.cad_controller.to_variant_point", lambda *xyz: xyz)
    return controller, db, events


def simulate_degenerate_output(ctrl):
    """AutoCAD returned degenerate geometry for an otherwise valid request."""
    add = ctrl.doc.ModelSpace.AddLine.side_effect
    ctrl.doc.ModelSpace.AddLine.side_effect = lambda start, end: add(start, start)


def test_each_step_validates_and_stops_at_new_high_before_next_write(drawing):
    ctrl, db, events = drawing
    simulate_degenerate_output(ctrl)
    result = plan.execute_cad_plan({"steps": [line(), line()]}, allow_modify=True, validate_after_each_step=True)
    assert result["ok"] is False
    assert events == ["begin", "write", "end", "U"]
    assert result["data"]["rollback_status"]["ok"]
    assert result["data"]["failed_step"]["step_id"] == "step_1"
    assert result["data"]["after_artifacts"]["validation"]["data"]["validation_report"]["passed"] is False
    assert db.get_scan_state()["stale"]


def test_existing_high_issue_is_reported_without_undoing_a_good_change(drawing):
    ctrl, db, events = drawing
    ctrl.doc.ModelSpace.AddLine([0, 0, 0], [0, 0, 0])
    events.clear()
    result = plan.execute_cad_plan({"steps": [line()]}, allow_modify=True)
    assert result["ok"], result
    assert events == ["begin", "write", "end"]
    assert result["data"]["validation_summary"]["baseline_high_count"] == 1
    assert not result["data"]["validation_summary"]["new_high_ids"]
    assert not result["data"]["after_artifacts"]["validation"]["data"]["validation_report"]["passed"]
    assert db.get_scan_state()["complete"]


def test_disabling_high_rollback_keeps_failure_visible_and_closes_group(drawing):
    ctrl, db, events = drawing
    simulate_degenerate_output(ctrl)
    result = plan.execute_cad_plan({"steps": [line()]}, allow_modify=True, rollback_on_high_severity_validation=False)
    assert not result["ok"]
    assert events == ["begin", "write", "end"]
    assert result["data"]["rollback_status"] is None


def test_refuses_to_write_if_baseline_scan_failed(drawing, monkeypatch):
    ctrl, db, events = drawing
    monkeypatch.setattr(ctrl, "scan_model_space", lambda *a, **kw: {"success": False, "message": "busy"})
    result = plan.execute_cad_plan({"steps": [line()]}, allow_modify=True)
    assert not result["ok"]
    assert not events


@pytest.mark.parametrize(
    ("kind", "expected", "passes"),
    [
        ("layer", "0", True),
        ("layer", "wrong", False),
        ("distance", 5, True),
        ("distance", 8, False),
        ("entity_type", "AcDbLine", True),
        ("entity_type", "AcDbCircle", False),
        ("radius", 3, False),
    ],
)
def test_postconditions_read_native_entity_even_without_full_validation(drawing, kind, expected, passes):
    ctrl, db, events = drawing
    step = {
        **line(),
        "save_as": "$line",
        "postconditions": [
            {"type": kind, "target": "$line", "value": expected},
        ],
    }
    result = plan.execute_cad_plan({"steps": [step]}, allow_modify=True, validate_after_plan=False)
    assert result["ok"] is passes, result
    assert result["data"]["postconditions"][0]["ok"] is passes
    assert ("U" in events) is (not passes)


def test_document_switch_between_steps_cannot_retarget_transaction(drawing):
    ctrl, db, events = drawing
    original = ctrl.doc
    second = MagicMock(Name="B.dwg")
    add = original.ModelSpace.AddLine.side_effect

    def add_and_switch(start, end):
        result = add(start, end)
        ctrl.acad.ActiveDocument = second
        return result

    original.ModelSpace.AddLine.side_effect = add_and_switch
    result = plan.execute_cad_plan({"steps": [line(), line()]}, allow_modify=True, validate_after_plan=False)
    assert not result["ok"]
    second.ModelSpace.AddLine.assert_not_called()
    second.SendCommand.assert_not_called()
    second.EndUndoMark.assert_not_called()


def test_precondition_fails_before_undo_mark_and_any_writes(drawing):
    ctrl, db, events = drawing
    ctrl.doc.ModelSpace.AddLine([0, 0, 0], [5, 0, 0])
    events.clear()
    batch = {"preconditions": [{"type": "end_point", "target": "1", "value": [6, 0]}], "steps": [line()]}
    result = plan.execute_cad_plan(batch, allow_modify=True)
    assert not result["ok"] and result["data"]["phase"] == "preconditions"
    assert result["data"]["preconditions"][0]["actual"] == [5, 0, 0]
    assert not events


@pytest.mark.parametrize(
    ("kind", "expected", "passed"),
    [
        ("start_point", [0, 0], True),
        ("end_point", [5, 0, 0], True),
        ("end_point", [5, 0, 0.001], False),
        ("end_point", [5.0000001, 0], True),
        ("center", [0, 0], False),
    ],
)
def test_final_design_checks_run_even_if_full_validation_is_off(drawing, kind, expected, passed):
    _, _, events = drawing
    batch = {
        "steps": [{**line(), "save_as": "$axis"}],
        "bindings": {"axis": "$axis"},
        "postconditions": [{"type": kind, "target": "$axis", "value": expected}],
    }
    result = plan.execute_cad_plan(batch, allow_modify=True, validate_after_plan=False)
    assert result["ok"] is passed
    assert result["data"]["final_checks"][0]["ok"] is passed
    assert ("U" in events) is (not passed)
    if passed:
        assert result["data"]["bindings"] == {"axis": "1"}
        assert result["data"]["binding_id"].startswith("bindings_")


def test_indirect_change_to_preserved_geometry_requests_undo(drawing):
    ctrl, _, events = drawing
    add = ctrl.doc.ModelSpace.AddLine.side_effect
    protected = add([0, 0, 0], [3, 0, 0])
    events.clear()

    def write_with_side_effect(start, end):
        protected.EndPoint[0] = 99
        return add(start, end)

    ctrl.doc.ModelSpace.AddLine.side_effect = write_with_side_effect
    batch = {"steps": [line()], "preserve": [{"target": "1", "properties": ["start_point", "end_point", "layer"]}]}
    result = plan.execute_cad_plan(batch, allow_modify=True, validate_after_plan=False)
    assert not result["ok"] and [c["ok"] for c in result["data"]["preservation_checks"]] == [True, False, True]
    assert events == ["begin", "write", "end", "U"]


def test_an_unreadable_protection_refuses_the_first_write(drawing):
    ctrl, _, events = drawing
    ctrl.doc.ModelSpace.AddLine([0, 0, 0], [5, 0, 0])
    events.clear()
    result = plan.execute_cad_plan(
        {"steps": [line()], "preserve": [{"target": "1", "properties": ["circle"]}]},
        allow_modify=True,
        validate_after_plan=False,
    )
    assert not result["ok"] and result["data"]["phase"] == "preconditions"
    assert not events


@pytest.mark.parametrize("bindings", [{"missing": "FF"}, {"one": "$axis", "other": "1"}])
def test_returned_feature_map_cannot_contain_missing_or_repeated_handles(drawing, bindings):
    _, _, events = drawing
    result = plan.execute_cad_plan(
        {"steps": [{**line(), "save_as": "$axis"}], "bindings": bindings}, allow_modify=True, validate_after_plan=False
    )
    assert not result["ok"] and "bindings" not in result["data"]
    assert "U" in events


def test_wrong_expected_type_stops_dependent_and_unrelated_steps(drawing):
    _, _, events = drawing
    batch = {
        "steps": [
            {**line(), "step_id": "a", "save_as": "$x", "expect": {"entity_type": "AcDbCircle"}},
            {"step_id": "b", "op": "move_entity", "args": {"handle": "$x", "from_point": [0, 0], "to_point": [1, 1]}},
            {**line(), "step_id": "c", "depends_on": ["b"]},
            {**line(), "step_id": "standalone"},
        ]
    }
    result = plan.execute_cad_plan(batch, allow_modify=True, validate_after_plan=False)
    assert not result["ok"]
    assert result["data"]["impact"] == {
        "failed_step_id": "a",
        "dependent_steps": ["b", "c"],
        "not_run": ["b", "c", "standalone"],
    }
    assert events == ["begin", "write", "end", "U"]


def test_native_circle_preservation_checks_orientation(drawing):
    from src.cad_understanding.plan_verification import check_condition

    ctrl, _, _ = drawing
    circle = SimpleNamespace(
        Handle="A", Layer="PART", ObjectName="AcDbCircle", Center=(5, 8, 0), Radius=5, Normal=(1, 0, 0)
    )
    ctrl.doc.HandleToObject.side_effect = lambda _: circle
    condition = {
        "type": "circle",
        "target": "A",
        "value": {"center": [5, 8], "radius": 5, "layer": "part", "normal": [0, 0, 1]},
    }
    assert not check_condition(condition)["ok"]
    circle.Normal = (0, 0, 1)
    assert check_condition(condition)["ok"]
