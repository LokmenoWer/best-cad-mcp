"""End-to-end plan checks with an in-memory AutoCAD model and real SQLite."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.cad_controller import CADController
from src.cad_database import CADDatabase
from src.cad_tools import drawing_tools, file_tools, query_tools
from src.cad_understanding import plan, plan_verification, run_history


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


def test_scan_versions_cover_the_baseline_and_each_verified_step(drawing):
    _, db, _ = drawing
    result = plan.execute_cad_plan({"steps": [line(4), line(7)]}, allow_modify=True, validate_after_each_step=True)
    assert result["ok"], result
    scans = result["data"]["validation_summary"]["scans"]
    assert [s["step_id"] for s in scans] == [None, "step_1", "step_2"]
    assert [s["total_available"] for s in scans] == [0, 1, 2]
    assert [s["entity_count_delta"] for s in scans] == [None, 1, 1]
    assert all(s["drawing_id"] == db.get_context().drawing_id and not s["cache_hit"] for s in scans)
    assert all(s["elapsed_ms"] >= 0 for s in scans)
    assert len({s["scan_id"] for s in scans}) == 3
    assert [s["previous_scan_id"] for s in scans[1:]] == [s["scan_id"] for s in scans[:-1]]
    assert scans[-1]["scan_id"] == db.get_scan_state()["scan_id"]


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


def test_plan_resolves_annotation_frame_members_before_checking(drawing):
    _, _, events = drawing
    box = {"bbox": [1, -1, 4, 1], "handles": ["$frame"]}
    batch = {"annotation_boxes": [box], "steps": [{**line(), "save_as": "$frame"}, line(9)]}
    assert plan.dry_run_cad_plan(batch)["data"]["annotation_boxes"] == [box]
    result = plan.execute_cad_plan(batch, allow_modify=True, validate_after_each_step=True)
    assert not result["ok"] and result["data"]["phase"] == "verification"
    report = result["data"]["after_artifacts"]["validation"]["data"]["validation_report"]
    assert report["issues"][0]["issue_type"] == "annotation_overlap"
    assert report["issues"][0]["actual"]["crossing_handle"] == "2"
    assert events == ["begin", "write", "write", "end", "U"]


@pytest.mark.parametrize("box", [
    {"bbox": [1, 2, 1, 4]}, {"bbox": [0, 0, 1, 1], "handles": ["$missing"]},
    {"bbox": [0, 0, 1, float("nan")]}, {"bbox": [0, 0, 1, 1], "handle": "bad"}, 42,
])
def test_invalid_annotation_frame_refused_before_any_writes(box):
    assert not plan.validate_cad_plan({"annotation_boxes": [box], "steps": [line()]})["ok"]


@pytest.mark.parametrize("phase,writes,attempts", [
    ("dispatch", 1, 1), ("readback", 2, 1), ("final_checks", 2, 1),
    ("verification_scan", 2, 2), ("step_receipt", 2, 1),
])
def test_failure_receipt_identifies_phase_without_confirming_or_replaying(drawing, monkeypatch, phase, writes, attempts):
    ctrl, db, events = drawing
    batch = {"steps": [line(5), line(6)]}
    add = ctrl.doc.ModelSpace.AddLine.side_effect
    scan = plan_verification.fresh_scan
    after = run_history.PlanRun.after_step
    calls = []

    def reject(*args):
        calls.append(phase)
        raise RuntimeError("PRIVATE_TEXT call was rejected -2147418111")

    if phase == "dispatch":
        ctrl.doc.ModelSpace.AddLine.side_effect = lambda a, b: reject() if "write" in events else add(a, b)
    elif phase == "verification_scan":
        monkeypatch.setattr(ctrl, "_wait_quiescent", lambda timeout: True)
        monkeypatch.setattr(plan_verification, "fresh_scan", lambda: reject() if "write" in events else scan())
    elif phase == "step_receipt":
        monkeypatch.setattr(run_history.PlanRun, "after_step", lambda r, i, o: reject() if i else after(r, i, o))
    else:
        target = batch if phase == "final_checks" else batch["steps"][1]
        target["postconditions"] = [{"type": "exists", "target": "2"}]
        monkeypatch.setattr(ctrl, "read_condition_value", reject)
    result = plan.execute_cad_plan(batch, allow_modify=True, request_id="two")
    assert not result["ok"] and result["data"]["phase"] == phase
    assert events == ["begin"] + ["write"] * writes + ["end", "U"]
    assert len(calls) == attempts
    data = run_history.get_cad_plan_run(database=db, request_id="two")["data"]
    run = data["run"]
    assert run["status"] == "rollback_requested" and not run["replay_allowed"] and run["needs_rescan"]
    assert run["completed_steps"] == run["pending_step"] == 1
    assert data["steps"][1]["status"] == "unconfirmed" and "PRIVATE_TEXT" not in str(data)
    assert run["evidence"].items() >= dict(
        phase=phase, failed_step_id="step_2", category="temporarily_busy", hresult=-2147418111,
        attempt_count=attempts, undo_requested=True,
    ).items()


@pytest.mark.parametrize("outcome", ["complete", "switched", "partial", "busy"])
def test_only_retry_a_busy_scan_of_the_original_drawing(drawing, monkeypatch, outcome):
    ctrl, _, events = drawing
    scan = plan_verification.fresh_scan
    calls = []

    def flaky_scan():
        if "write" in events:
            calls.append("scan")
            if len(calls) == 1:
                raise RuntimeError("call was rejected -2147418111")
            if outcome == "partial":
                return SimpleNamespace(fields={"scan": {"complete": False}})
        return scan()

    def wait(timeout):
        if outcome == "switched":
            ctrl.acad.ActiveDocument = MagicMock()
        return outcome != "busy"

    monkeypatch.setattr(plan_verification, "fresh_scan", flaky_scan)
    monkeypatch.setattr(ctrl, "_wait_quiescent", wait)
    result = plan.execute_cad_plan({"steps": [line()]}, allow_modify=True)
    assert result["ok"] is (outcome == "complete")
    assert len(calls) == (1 if outcome in {"switched", "busy"} else 2)
    assert events.count("write") == 1
