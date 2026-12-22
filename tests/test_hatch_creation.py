"""Exercise the ActiveX first-loop requirement without loading an AutoCAD drawing."""

from __future__ import annotations

from copy import deepcopy
import math
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.cad_controller import CADController
from src.cad_database import CADDatabase
from src.cad_tools import file_tools, hatch_tools, query_tools, utility_tools
from src.cad_understanding import plan
from src.cad_understanding.run_history import get_cad_plan_run
from src.document_scope import UndoGroup, document_scope
from src.operation_result import failure_message, output_handles


class Hatch:
    """Reject even property reads on a new hatch before its outer loop is valid."""

    def __init__(self, events, *, fail, pattern, associative):
        self._events = events
        self._fail = fail
        self._valid = False
        self._loops = []
        self.Handle = "F1"
        self.OwnerID = 42
        self.ObjectID = 241
        self.Elevation = 0.0
        self.Normal = (0, 0, 1)
        self.ObjectName = "AcDbHatch"
        self.NumberOfLoops = 0
        self.PatternName = pattern
        self.AssociativeHatch = associative
        self.Layer = "M-HATCH"

    def __getattribute__(self, key):
        if not key.startswith("_") and key != "AppendOuterLoop" and not object.__getattribute__(self, "_valid"):
            raise AssertionError(f"Autodesk requires AppendOuterLoop first, accessed {key}")
        return object.__getattribute__(self, key)

    def AppendOuterLoop(self, entities):
        self._events.append(("append", [e.Handle for e in entities]))
        if self._fail == "append":
            raise RuntimeError("Rejected outer loop")
        self._valid = True
        if self._fail != "loop_count":
            self._loops.append(tuple(entities))
            self.NumberOfLoops += 1

    def AppendInnerLoop(self, entities):
        self._events.append(("inner", [e.Handle for e in entities]))
        self._loops.append(tuple(entities))
        self.NumberOfLoops += 1

    def GetLoopAt(self, index):
        return self._loops[index]

    def Evaluate(self):
        self._events.append(("evaluate", self.NumberOfLoops))
        if self._fail == "evaluate":
            raise RuntimeError("Evaluation failed")
        if self._fail == "pattern":
            self.PatternName = "SOLID"
        if self._fail == "associative":
            self.AssociativeHatch = False
        if self._fail == "layer":
            self.Layer = "0"
        if self._fail == "handle":
            self.Handle = ""


@pytest.fixture
def drawing(monkeypatch):
    ctrl = object.__new__(CADController)
    ctrl._initialized = False
    ctrl.__init__()
    events = []
    entities = {
        "A1": SimpleNamespace(Handle="A1", ObjectName="AcDbCircle", Center=(4, 4, 0), Radius=1),
        "A2": SimpleNamespace(
            Handle="A2",
            ObjectName="AcDbPolyline",
            Closed=True,
            Coordinates=(0, 0, 40, 0, 40, 25, 0, 25),
            Elevation=0,
        ),
        "A3": SimpleNamespace(Handle="A3", ObjectName="AcDbPolyline", Closed=False),
        "A4": SimpleNamespace(Handle="A4", ObjectName="AcDbText"),
        "A5": SimpleNamespace(Handle="A5", ObjectName="AcDbEllipse", StartParameter=0, EndParameter=1),
    }
    points = [(8, 5, 0), (18, 5, 0), (18, 10, 0), (8, 10, 0), (8, 5, 0)]
    for i, (a, b) in enumerate(zip(points, points[1:])):
        key = f"B{i}"
        entities[key] = SimpleNamespace(Handle=key, ObjectName="AcDbLine", StartPoint=a, EndPoint=b)
    for key, entity in entities.items():
        entity.OwnerID = 42
        entity.ObjectID = int(key, 16)
        entity.Normal = (0, 0, 1)
    doc = MagicMock(Name="Drawing1.dwg", FullName="Drawing1.dwg")
    doc.ModelSpace.Count = doc.PaperSpace.Count = 0
    doc.HandleToObject.side_effect = entities.__getitem__
    ctrl.acad = SimpleNamespace(Documents=SimpleNamespace(Count=1), ActiveDocument=doc)
    ctrl.doc = doc
    ctrl._get_active_autocad = MagicMock(side_effect=AssertionError("Must not attach to AutoCAD"))
    ctrl.create_layer = MagicMock(return_value={"success": True})
    ctrl.set_current_layer = MagicMock(return_value={"success": True})
    fixture = SimpleNamespace(ctrl=ctrl, doc=doc, events=events, entities=entities, fail=None)

    def create(kind, pattern, associative):
        events.append(("create", kind, pattern, associative))
        if fixture.fail == "create":
            raise RuntimeError("Creation failed")
        entities["F1"] = Hatch(events, fail=fixture.fail, pattern=pattern, associative=associative)
        return entities["F1"]

    doc.ModelSpace.AddHatch.side_effect = create
    monkeypatch.setattr("win32com.client.VARIANT", lambda vt, value: tuple(value))
    for module in (file_tools, query_tools, utility_tools, hatch_tools):
        monkeypatch.setattr(module, "ctrl", ctrl)
        monkeypatch.setattr(module, "db", MagicMock())
    return fixture


class ExistingHatch:
    ObjectName = "AcDbHatch"
    Handle = "BA"
    HatchObjectType = 0
    PatternType = 1
    PatternName = "ANSI31"
    PatternDouble = False
    PatternScale = 1.0
    PatternAngle = 0.0
    HatchStyle = 0

    def __init__(self):
        self.Evaluate = MagicMock()


@pytest.fixture
def hatch(drawing):
    drawing.entities["BA"] = ExistingHatch()
    return drawing.entities["BA"]


@pytest.mark.parametrize(
    ("initial", "args"),
    [
        ({}, {}),
        ({}, {"pattern_scale": 0}),
        ({}, {"pattern_scale": math.inf}),
        ({}, {"pattern_scale": 2, "pattern_angle": math.nan}),
        ({}, {"pattern_scale": 2, "hatch_style": 3}),
        ({}, {"pattern_scale": 2, "pattern_double": True}),
        ({"PatternType": 2}, {"pattern_double": False}),
        ({"PatternType": 0}, {"pattern_scale": 2, "pattern_double": True}),
        ({"PatternType": 9}, {"pattern_scale": 2}),
        ({"HatchObjectType": 1}, {"pattern_angle": 30, "hatch_style": 2}),
        ({"PatternName": "_SOLID"}, {"pattern_scale": 2}),
        ({"PatternAngle": None}, {"pattern_scale": 2, "pattern_angle": 45}),
    ],
)
def test_hatch_rejects_unsupported_edits_before_any_setter(drawing, hatch, initial, args):
    vars(hatch).update(initial)
    before = vars(hatch).copy()
    stale = MagicMock()
    with document_scope(invalidate=stale):
        assert failure_message(hatch_tools.hatch_set_properties("BA", **args))
    assert vars(hatch) == before
    hatch.Evaluate.assert_not_called()
    stale.assert_not_called()


def test_hatch_default_values_are_valid_no_ops(drawing, hatch):
    stale = MagicMock()
    with document_scope(invalidate=stale):
        result = drawing.ctrl.hatch_set_properties("BA", pattern_scale=1, pattern_angle=360, hatch_style=0)
    assert result["success"] and result["existing"]
    hatch.Evaluate.assert_not_called()
    stale.assert_not_called()


def test_native_angles_support_wrapping_and_readback_with_opposite_sign(drawing, hatch):
    hatch.PatternType = 2

    def evaluate():
        assert hatch.PatternAngle == pytest.approx(math.radians(330))
        hatch.PatternAngle -= math.tau

    hatch.Evaluate.side_effect = evaluate
    result = drawing.ctrl.hatch_set_properties("BA", pattern_scale=1.25, pattern_angle=-390, hatch_style=2)
    assert result["success"], result
    assert result["changed"] == pytest.approx({"pattern_scale": 1.25, "pattern_angle": -30, "hatch_style": 2})
    hatch.Evaluate.assert_called_once()


def test_user_defined_hatch_accepts_variant_bool_and_gradients_allow_style_only(drawing, hatch):
    hatch.PatternType, hatch.PatternName = 0, "*U"
    hatch.Evaluate.side_effect = lambda: setattr(hatch, "PatternDouble", -1)
    result = drawing.ctrl.hatch_set_properties("BA", pattern_double=True)
    assert result["success"] and result["changed"]["pattern_double"] is True
    hatch.HatchObjectType = 1
    hatch.Evaluate.side_effect = None
    assert drawing.ctrl.hatch_set_properties("BA", hatch_style=1)["success"]
    assert hatch.HatchStyle == 1


@pytest.mark.parametrize("silent_field", ["PatternAngle", "PatternScale", "HatchStyle", "PatternDouble"])
def test_lost_hatch_write_fails_and_restores_other_fields(drawing, hatch, silent_field):
    initial = getattr(hatch, silent_field)
    edits = {"pattern_angle": 90, "hatch_style": 1}
    if silent_field == "PatternDouble":
        hatch.PatternType, hatch.PatternName = 0, "*U"
        edits["pattern_double"] = True
    else:
        edits["pattern_scale"] = 2
    hatch.Evaluate.side_effect = lambda: setattr(hatch, silent_field, initial)
    stale = MagicMock()
    drawing.ctrl._undo_group = UndoGroup("hatch", drawing.doc)
    with document_scope(invalidate=stale):
        result = drawing.ctrl.hatch_set_properties("BA", **edits)
    assert not result["success"] and result["restored"] and "mismatch" in result["message"], result
    assert (hatch.PatternScale, hatch.PatternAngle, hatch.PatternDouble, hatch.HatchStyle) == (1, 0, False, 0)
    assert drawing.ctrl._undo_group.wrote
    stale.assert_called_once()


def test_hatch_setter_can_raise_after_writing_and_still_be_restored(drawing):
    class FailedSetter(ExistingHatch):
        def __setattr__(self, key, value):
            super().__setattr__(key, value)
            if key == "PatternAngle" and value:
                raise RuntimeError("angle setter raised")

    drawing.entities["BA"] = hatch = FailedSetter()
    result = drawing.ctrl.hatch_set_properties("BA", pattern_scale=2, pattern_angle=35)
    assert not result["success"] and result["restored"] and "angle setter" in result["message"]
    assert (hatch.PatternScale, hatch.PatternAngle) == (1, 0)


def test_hatch_does_not_claim_an_unverified_restore(drawing, hatch):
    hatch.Evaluate.side_effect = lambda: setattr(hatch, "PatternScale", 5)
    result = drawing.ctrl.hatch_set_properties("BA", pattern_scale=2)
    assert not result["success"] and not result["restored"]
    assert "BA" in result["message"] and "unconfirmed" in result["message"]


def test_first_native_operation_is_the_outer_loop_and_readback_is_a_real_handle(drawing):
    result = utility_tools.add_hatch("斜线", layer="M-HATCH", color="cyan", boundary_handles=["a1"])
    assert result.ok and output_handles(result) == ["F1"]
    assert result.fields["loop_count"] == 1
    assert drawing.events == [("create", 1, "ANSI31", True), ("append", ["A1"]), ("evaluate", 1)]
    assert drawing.entities["F1"].Color == 4
    drawing.doc.StartUndoMark.assert_called_once()
    drawing.doc.EndUndoMark.assert_called_once()
    drawing.doc.SendCommand.assert_not_called()
    assert drawing.ctrl._undo_group is None


def test_legacy_request_stays_off_the_dwg_until_same_document_commits_it_once(drawing):
    staged = utility_tools.add_hatch("实心", layer="M-HATCH", color="blue")
    key = staged.fields["pending_hatch_id"]
    assert key.startswith("pending-hatch:") and key in staged
    assert staged.ok and not staged.fields["created"] and "handle" not in staged.fields
    assert output_handles(staged) == []
    drawing.ctrl.create_layer.assert_not_called()
    drawing.doc.StartUndoMark.assert_not_called()
    assert not drawing.events

    drawing.ctrl.acad.ActiveDocument = SimpleNamespace(Name="Drawing1.dwg", FullName="Drawing1.dwg")
    assert "another drawing" in failure_message(hatch_tools.hatch_add_boundary(key, ["A1"]))
    drawing.ctrl.acad.ActiveDocument = drawing.doc
    assert failure_message(hatch_tools.hatch_add_boundary(key, ["BAD"]))
    assert not drawing.events
    created = hatch_tools.hatch_add_boundary(key, ["A2"])
    assert created.ok and output_handles(created) == ["F1"]
    assert drawing.entities["F1"].Color == 5
    assert drawing.events[0] == ("create", 1, "SOLID", True)
    assert failure_message(hatch_tools.hatch_add_boundary(key, ["A2"]))
    drawing.doc.ModelSpace.AddHatch.assert_called_once()
    assert hatch_tools.hatch_add_boundary("F1", ["A1"]).ok
    assert drawing.entities["F1"].NumberOfLoops == 2


@pytest.fixture
def filled(drawing):
    assert utility_tools.add_hatch(boundary_handles=["A2"]).ok
    drawing.events.clear()
    return drawing.entities["F1"]


EDGES = ["B0", "B1", "B2", "B3"]


def test_four_boundary_lines_define_one_inner_loop_and_one_native_receipt(drawing, filled):
    # GetLoopAt can expose one object or an array, and may reverse boundary traversal.
    filled.GetLoopAt = lambda i: filled._loops[i][0] if i == 0 else filled._loops[i][::-1]
    drawing.entities["B1"].StartPoint, drawing.entities["B1"].EndPoint = (18, 10, 0), (18, 5, 0)
    result = hatch_tools.hatch_add_inner_loop("f1", EDGES)
    assert result.ok and result.fields == {"handle": "F1", "count": 4, "islands": 1, "loop_count": 2}
    assert drawing.events == [("inner", EDGES), ("evaluate", 2)]
    assert failure_message(hatch_tools.hatch_add_inner_loop("F1", EDGES[::-1]))
    assert len(drawing.events) == 2


def test_real_handle_outer_loop_preserves_the_original_and_inner_loops(drawing, filled):
    assert hatch_tools.hatch_add_inner_loop("F1", EDGES).ok
    drawing.entities["A1"].Center = (55, 5, 0)
    native_append = filled.AppendOuterLoop

    def reorder(entities):
        native_append(entities)
        filled._loops[1:] = filled._loops[1:][::-1]

    filled.AppendOuterLoop = reorder
    added = hatch_tools.hatch_add_boundary("f1", ["a1"])
    assert added.ok and added.fields == {"handle": "F1", "count": 1, "loop_count": 3}
    assert failure_message(hatch_tools.hatch_add_boundary("F1", ["A1"]))
    assert drawing.events[-2:] == [("append", ["A1"]), ("evaluate", 3)]
    assert filled.NumberOfLoops == 3
    drawing.doc.ModelSpace.AddHatch.assert_called_once()


def test_detached_hatch_edges_are_verified_by_geometry(drawing):
    assert utility_tools.add_hatch(associativity=False, boundary_handles=["A2"]).ok
    hatch = drawing.entities["F1"]

    def detached(index):
        copies = deepcopy(hatch._loops[index])
        for item in copies:
            item.Handle = "0"
        return copies

    hatch.GetLoopAt = detached
    assert hatch_tools.hatch_add_inner_loop("F1", EDGES).ok
    assert failure_message(hatch_tools.hatch_add_inner_loop("F1", EDGES[::-1]))
    assert hatch.NumberOfLoops == 2


@pytest.mark.parametrize(
    ("kind", "properties"),
    [
        ("AcDbArc", {"StartPoint": (18, 5, 0), "EndPoint": (8, 5, 0)}),
        ("AcDbEllipse", {"StartPoint": (18, 5, 0), "EndPoint": (8, 5, 0)}),
        ("AcDbSpline", {"Closed": False, "FitPoints": (18, 5, 0, 14, 8, 0, 8, 5, 0)}),
        ("AcDbPolyline", {"Closed": False, "Coordinates": (18, 5, 14, 8, 8, 5), "Elevation": 0}),
        ("AcDb2dPolyline", {"Closed": False, "Coordinates": (18, 5, 0, 14, 8, 0, 8, 5, 0), "Elevation": 0}),
    ],
)
def test_mixed_open_curves_can_close_one_boundary_in_wcs(drawing, filled, kind, properties):
    drawing.entities["C1"] = SimpleNamespace(
        Handle="C1",
        OwnerID=42,
        ObjectName=kind,
        Normal=(0, 0, 1),
        **properties,
    )
    result = hatch_tools.hatch_add_inner_loop("F1", ["B0", "C1"])
    assert result.ok and result.fields["islands"] == 1 and filled.NumberOfLoops == 2


def test_unreadable_existing_loop_stops_before_appending(drawing, filled):
    filled.GetLoopAt = MagicMock(side_effect=RuntimeError("missing loop data"))
    result = hatch_tools.hatch_add_inner_loop("F1", EDGES)
    assert failure_message(result) and "missing loop data" in result
    assert not drawing.events


def test_legacy_controller_outer_loop_still_returns_the_native_object(drawing, filled):
    drawing.entities["A1"].Center = (55, 5, 0)
    assert drawing.ctrl.hatch_boundary(filled, [drawing.entities["A1"]]) is filled
    assert filled.NumberOfLoops == 2


@pytest.mark.parametrize("append", [hatch_tools.hatch_add_inner_loop, hatch_tools.hatch_add_boundary])
@pytest.mark.parametrize(
    "handles",
    [[], ["A4"], ["A3"], ["A5"], ["B0"], ["B0", "FF"], ["A1", "a1"], ["A1", "A2"], EDGES[:-1]],
)
def test_additional_loop_preflights_all_members_without_a_native_write(drawing, filled, append, handles):
    stale = MagicMock()
    with document_scope(invalidate=stale):
        assert failure_message(append("F1", handles))
    assert not drawing.events and filled.NumberOfLoops == 1
    stale.assert_not_called()


@pytest.mark.parametrize("append", [hatch_tools.hatch_add_inner_loop, hatch_tools.hatch_add_boundary])
@pytest.mark.parametrize(
    ("key", "prop", "value"),
    [
        ("A1", "Handle", "BE"),
        ("A1", "OwnerID", 987),
        ("F1", "Handle", "FA"),
        ("F1", "NumberOfLoops", True),
        ("F1", "NumberOfLoops", 0),
        ("F1", "ObjectName", "AcDbText"),
    ],
)
def test_loop_append_rejects_incorrect_identity_space_or_count(drawing, filled, append, key, prop, value):
    setattr(drawing.entities[key], prop, value)
    assert failure_message(append("F1", ["A1"]))
    assert not drawing.events


@pytest.mark.parametrize("append", [hatch_tools.hatch_add_inner_loop, hatch_tools.hatch_add_boundary])
@pytest.mark.parametrize("failure", ["lost_reply", "evaluate", "count", "new_loop", "old_loop", "read", "identity"])
def test_unknown_or_partial_loop_append_never_replays_or_reports_success(drawing, filled, append, failure):
    def put(entities):
        filled._loops.append(tuple(entities))
        if failure != "count":
            filled.NumberOfLoops += 1
        if failure == "lost_reply":
            raise RuntimeError("lost reply")

    def evaluate():
        if failure == "evaluate":
            raise RuntimeError("evaluation failed")
        if failure in {"new_loop", "old_loop"}:
            filled._loops[int(failure == "new_loop")] = (drawing.entities["B0"],)
        if failure == "read":
            filled.GetLoopAt = MagicMock(side_effect=RuntimeError("no native loop"))
        if failure == "identity":
            filled.Handle = "B1"

    setter = MagicMock(side_effect=put)
    filled.AppendInnerLoop = filled.AppendOuterLoop = setter
    filled.Evaluate = MagicMock(side_effect=evaluate)
    drawing.ctrl._undo_group = UndoGroup("hatch", drawing.doc)
    stale = MagicMock()
    with document_scope(invalidate=stale):
        result = append("F1", ["A1"])
    assert failure_message(result) and "Inspect hatch F1" in result
    assert not output_handles(result)
    assert drawing.ctrl._undo_group.wrote == (failure != "lost_reply")
    setter.assert_called_once()
    stale.assert_called_once()
    drawing.doc.SendCommand.assert_not_called()


@pytest.mark.parametrize("handles", [[], [""], ["A1", "a1"], ["A1", "BAD"], ["A3"], ["A4"], ["A5"]])
def test_invalid_boundary_never_starts_an_undo_group_or_changes_a_layer(drawing, handles):
    result = utility_tools.add_hatch(layer="M-HATCH", boundary_handles=handles)
    assert failure_message(result)
    assert not drawing.events
    drawing.doc.StartUndoMark.assert_not_called()
    drawing.doc.SendCommand.assert_not_called()
    drawing.ctrl.create_layer.assert_not_called()
    assert not drawing.ctrl._pending_hatches


@pytest.mark.parametrize("bad", [{"color": "unknown"}, {"layer": ""}, {"pattern_name": "  "}])
def test_invalid_options_are_not_even_staged(drawing, bad):
    assert failure_message(utility_tools.add_hatch(**bad))
    assert failure_message(utility_tools.add_hatch(boundary_handles=["A1"], **bad))
    assert not drawing.ctrl._pending_hatches and not drawing.events


@pytest.mark.parametrize("failure", ["append", "evaluate", "loop_count", "pattern", "associative", "handle"])
def test_partial_write_requests_one_owned_undo_and_never_replays(drawing, failure):
    drawing.fail = failure
    staged = utility_tools.add_hatch()
    key = staged.fields["pending_hatch_id"]
    failed = hatch_tools.hatch_add_boundary(key, ["A1"])
    assert failure_message(failed) and not output_handles(failed)
    assert failure_message(hatch_tools.hatch_add_boundary(key, ["A1"]))
    drawing.doc.ModelSpace.AddHatch.assert_called_once()
    drawing.doc.EndUndoMark.assert_called_once()
    drawing.doc.SendCommand.assert_called_once_with("U\n")
    assert drawing.ctrl._undo_group is None


def test_no_undo_of_last_user_write_when_native_creation_fails(drawing):
    drawing.fail = "create"
    assert failure_message(utility_tools.add_hatch(boundary_handles=["A2"]))
    drawing.doc.EndUndoMark.assert_called_once()
    drawing.doc.SendCommand.assert_not_called()


def _legacy_plan():
    return {
        "steps": [
            {
                "step_id": "fill",
                "op": "add_hatch",
                "args": {"pattern_name": "ANSI32", "layer": "M-HATCH"},
                "save_as": "$h",
                "postconditions": [{"type": "exists", "target": "$h"}],
                "expect": {"entity_type": "AcDbHatch"},
            },
            {
                "step_id": "boundary",
                "op": "hatch_add_boundary",
                "args": {"handle": "$h", "boundary_handles": ["A1"]},
                "depends_on": ["fill"],
                "save_as": "$filled",
                "postconditions": [{"type": "exists", "target": "$filled"}],
            },
        ],
        "postconditions": [{"type": "layer", "target": "$h", "value": "M-HATCH"}],
    }


def test_legacy_plan_checks_both_outputs_after_exactly_one_create_and_append(drawing):
    source = _legacy_plan()
    original = deepcopy(source)
    preview = plan.dry_run_cad_plan(source)
    assert preview["ok"], preview
    create, boundary = preview["data"]["steps"]
    assert create["args"]["boundary_handles"] == ["A1"]
    assert boundary["attached_by"] == "fill" and not boundary["would_modify_dwg"]
    assert not drawing.events
    result = plan.execute_cad_plan(source, allow_modify=True, validate_after_plan=False)
    assert result["ok"], result
    assert source == original
    assert result["data"]["state"] == {"h": "F1", "filled": "F1"}
    assert all(check["ok"] for check in result["data"]["postconditions"])
    assert result["data"]["results"][1]["result"]["attached_by"] == "fill"
    assert drawing.events == [("create", 1, "ANSI32", True), ("append", ["A1"]), ("evaluate", 1)]
    assert not drawing.ctrl._pending_hatches
    drawing.doc.StartUndoMark.assert_called_once()
    drawing.doc.EndUndoMark.assert_called_once()
    drawing.doc.SendCommand.assert_not_called()


def test_plan_owns_the_only_rollback_after_partial_creation(drawing):
    drawing.fail = "append"
    result = plan.execute_cad_plan(_legacy_plan(), allow_modify=True, validate_after_plan=False)
    assert not result["ok"]
    assert result["data"]["failed_step"]["step_id"] == "fill"
    drawing.doc.StartUndoMark.assert_called_once()
    drawing.doc.EndUndoMark.assert_called_once()
    drawing.doc.SendCommand.assert_called_once_with("U\n")


def test_direct_boundary_plan_and_dangling_legacy_rejection(drawing):
    source = _legacy_plan()
    source["steps"].pop()
    rejected = plan.execute_cad_plan(source, allow_modify=True, validate_after_plan=False)
    assert not rejected["ok"]
    assert "boundary_handles" in str(rejected["data"]["errors"])
    drawing.doc.StartUndoMark.assert_not_called()
    source["steps"][0]["args"]["boundary_handles"] = ["A2"]
    result = plan.execute_cad_plan(source, allow_modify=True, validate_after_plan=False)
    assert result["ok"], result
    assert result["data"]["state"] == {"h": "F1"}
    assert drawing.events[1] == ("append", ["A2"])


def test_journal_reserves_the_prepared_hatch_and_rejects_replays(drawing, monkeypatch, tmp_path):
    db = CADDatabase(str(tmp_path / "hatch-journal.db"))
    db.configure_context(workspace_id="hatch", conversation_id="client", thread_id="t", drawing_name="Drawing1.dwg")
    monkeypatch.setattr(query_tools, "db", db)
    monkeypatch.setattr(drawing.ctrl, "get_document_info", lambda: {"name": "Drawing1.dwg", "full_name": ""})
    source = _legacy_plan()
    options = dict(request_id="legacy-fill", allow_modify=True, validate_after_plan=False)
    result = plan.execute_cad_plan(source, **options)
    assert result["ok"], result
    receipt = get_cad_plan_run(database=db, request_id="legacy-fill")
    assert receipt["ok"] and receipt["data"]["run"]["status"] == "completed", receipt
    assert receipt["data"]["run"]["completed_steps"] == 2
    assert [s["step_id"] for s in receipt["data"]["steps"]] == ["fill", "boundary"]
    assert result["data"]["state"] == {"h": "F1", "filled": "F1"}
    assert plan.execute_cad_plan(source, **options)["data"]["error_code"] == "duplicate_request"
    source["steps"][0]["args"]["boundary_handles"] = ["A1"]
    assert plan.execute_cad_plan(source, **options)["data"]["error_code"] == "request_mismatch"
    drawing.doc.ModelSpace.AddHatch.assert_called_once()
