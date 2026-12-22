"""Offline checks for closed command input, direct line edits, and geometry receipts."""

from math import dist
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src import cad_controller
from src.cad_controller import CADController
from src.cad_tools import edit_tools
from src.operation_result import failure_message, output_handles


class Line:
    ObjectName = "AcDbLine"

    def __init__(self, handle, start=(0, 0, 0), end=(20, 0, 0)):
        self.Handle, self.StartPoint, self.EndPoint = handle, start, end

    @property
    def Length(self):
        return dist(self.StartPoint, self.EndPoint)


class Space(dict):
    Count = property(len)

    def Item(self, index):
        return list(self.values())[index]


@pytest.fixture
def cad(monkeypatch):
    ctrl = object.__new__(CADController)
    ctrl._initialized = False
    ctrl.__init__()
    space = Space(A=Line("A"), B=Line("B", (20, 0, 0), (20, 15, 0)))
    variables = {"CMDACTIVE": 0, "TILEMODE": 1}
    ctrl.doc = SimpleNamespace(
        ModelSpace=space, HandleToObject=space.__getitem__, GetVariable=variables.__getitem__, variables=variables
    )
    ctrl.acad = SimpleNamespace(Documents=SimpleNamespace(Count=1), ActiveDocument=ctrl.doc)
    ctrl._ensure_connected = lambda: None
    ctrl.run_lisp = Mock(return_value={"success": True})
    monkeypatch.setattr(cad_controller.win32com.client, "VARIANT", lambda kind, value: value)
    monkeypatch.setattr(edit_tools, "ctrl", ctrl)
    monkeypatch.setattr(edit_tools, "db", Mock())
    return ctrl


def _closed_command(cad, name):
    cad.run_lisp.assert_called_once()
    text = cad.run_lisp.call_args.args[0]
    assert f'(command-s "_.{name}"' in text and "(command " not in text
    assert text.count("(") == text.count(")")
    assert "vl-catch-all-apply" in text and "(setvar key old)" in text
    assert "pause" not in text.lower()
    return text


@pytest.mark.parametrize(
    ("call", "name"),
    [
        (lambda: edit_tools.fillet_entities("A", "B", 3), "FILLET"),
        (lambda: edit_tools.chamfer_entities("A", "B", 2, 3), "CHAMFER"),
        (lambda: edit_tools.break_entity("A", 2, 0), "BREAK"),
        (lambda: edit_tools.join_entities(["A", "B"]), "JOIN"),
        (lambda: edit_tools.divide_entity("A", 4), "DIVIDE"),
        (lambda: edit_tools.measure_entity("A", 5), "MEASURE"),
        (lambda: edit_tools.align_entities(["A"], [[[0, 0], [1, 2]]]), "ALIGN"),
    ],
)
def test_idle_without_an_edit_is_failure(cad, call, name):
    if name == "JOIN":
        cad.doc.ModelSpace["B"].EndPoint = (30, 0, 0)
    assert failure_message(call())
    _closed_command(cad, name)


def test_busy_or_unknown_targets_never_dispatch(cad):
    assert failure_message(edit_tools.join_entities(["A", "a"]))
    assert failure_message(edit_tools.fillet_entities("A", "C", 1))
    assert failure_message(edit_tools.break_entity("A", 3, 0, point2_y=1))
    assert failure_message(edit_tools.align_entities(["A"], [[0, 0, 0]]))
    assert failure_message(edit_tools.divide_entity("A", 32768))
    cad.doc.variables["CMDACTIVE"] = 1
    assert failure_message(edit_tools.chamfer_entities("A", "B", 3, 4))
    assert failure_message(edit_tools.lengthen_entity("A", "delta", 5))
    assert cad.doc.ModelSpace["A"].Length == 20
    cad.run_lisp.assert_not_called()


def test_preflight_rejects_mixed_join_and_incomplete_intersections_before_first_edit(cad):
    space = cad.doc.ModelSpace
    space["C"] = Line("C", (20, 0, 0), (30, 0, 0))
    before = {key: cad._edit_signature(line) for key, line in space.items()}
    assert failure_message(edit_tools.join_entities(["A", "C", "B"]))
    space["A"].IntersectWith = Mock(return_value=(15, 0, 0))
    space["C"].IntersectWith = Mock(return_value=())
    assert not cad.trim(["A", "C"], ["B"])["success"]
    assert not cad.extend(["A", "C"], ["FFFFF0"])["success"]
    assert failure_message(edit_tools.align_entities(["A", "FFFFF0"], [[[0, 0], [4, 0]]]))
    assert {key: cad._edit_signature(line) for key, line in space.items()} == before
    cad.run_lisp.assert_not_called()
    edit_tools.db.invalidate_entity_geometry.assert_not_called()


@pytest.mark.parametrize("applied_before_failure", (True, False))
def test_lengthen_restores_both_ends_after_second_setter_fails(cad, applied_before_failure):
    class FailingLine(Line):
        attempts = 0

        def __setattr__(self, name, value):
            if name == "EndPoint" and tuple(value) == (22, 0, 0):
                self.attempts += 1
                if applied_before_failure:
                    super().__setattr__(name, value)
                raise RuntimeError("Endpoint rejected")
            super().__setattr__(name, value)

    line = cad.doc.ModelSpace["A"] = FailingLine("A")
    original = cad._edit_signature(line)
    result = edit_tools.lengthen_entity("A", "delta", 4, "both")
    assert failure_message(result) and "Endpoint rejected" in result
    assert cad._edit_signature(line) == original
    assert line.attempts == 1
    cad.run_lisp.assert_not_called()


def test_compensation_does_not_overwrite_an_independent_change(cad):
    class ChangedLine(Line):
        def __setattr__(self, name, value):
            if name == "EndPoint" and tuple(value) == (22, 0, 0):
                self.StartPoint = (2, 3, 4)
                raise RuntimeError("New external edit")
            super().__setattr__(name, value)

    line = cad.doc.ModelSpace["A"] = ChangedLine("A")
    result = edit_tools.lengthen_entity("A", "delta", 4, "both")
    assert failure_message(result) and "Partial line edit" in result
    assert line.StartPoint == (2, 3, 4)
    assert line.EndPoint == (20, 0, 0)


@pytest.mark.parametrize("switch", [False, True])
def test_lost_command_completion_does_not_replay(cad, switch):
    def lost(_):
        if switch:
            cad.acad.ActiveDocument = SimpleNamespace()
        else:
            cad.doc.variables["CMDACTIVE"] = 1
        return {"success": True}

    cad.run_lisp.side_effect = lost
    result = edit_tools.break_entity("A", 4, 0)
    assert failure_message(result) and "original idle document" in result
    cad.run_lisp.assert_called_once()
    assert cad.doc.ModelSpace["A"].Length == 20


def test_created_arc_and_unexpected_object_type(cad):
    def create(_):
        cad.doc.ModelSpace["C"] = SimpleNamespace(ObjectName="AcDbArc", Handle="C")
        return {"success": True}

    cad.run_lisp.side_effect = create
    result = edit_tools.fillet_entities("A", "B", 3)
    assert output_handles(result) == ["C"]
    assert '(setvar "FILLETRAD" 3)' in _closed_command(cad, "FILLET")
    del cad.doc.ModelSpace["C"]
    assert failure_message(edit_tools.chamfer_entities("A", "B", 3, 4))


@pytest.mark.parametrize(("kind", "mark"), [("AcDbPoint", ""), ("AcDbBlockReference", "FASTENER")])
def test_markers_return_only_new_objects_and_detect_missing_markers(cad, kind, mark):
    def place(_):
        for key in ("C", "D", "E"):
            cad.doc.ModelSpace[key] = SimpleNamespace(ObjectName=kind, Handle=key)
        return {"success": True}

    cad.run_lisp.side_effect = place
    result = edit_tools.divide_entity("A", 4, block_name=mark)
    assert output_handles(result) == ["C", "D", "E"]
    text = _closed_command(cad, "DIVIDE")
    assert ('"_B" "FASTENER" "_Y"' in text) == bool(mark)
    assert failure_message(edit_tools.divide_entity("A", 4, block_name=mark))


def test_trim_and_extend_choose_shortest_tail_and_nearest_finite_boundary(cad):
    line = cad.doc.ModelSpace["A"]
    line.IntersectWith = Mock(return_value=(5, 0, 0, 19, 0, 0))
    assert not failure_message(edit_tools.trim_entity("A", ["B"]))
    line.IntersectWith.assert_called_once_with(cad.doc.ModelSpace["B"], 0)
    assert tuple(line.EndPoint) == (19, 0, 0)
    line.IntersectWith.return_value = (-3, 0, 0, 24, 0, 0)
    assert not failure_message(edit_tools.extend_entity("A", ["B"]))
    line.IntersectWith.assert_called_with(cad.doc.ModelSpace["B"], 1)
    assert tuple(line.StartPoint) == (-3, 0, 0)
    line.IntersectWith.return_value = ()
    assert failure_message(edit_tools.trim_entity("A", ["B"]))
    assert failure_message(edit_tools.extend_entity("A", ["A"]))
    assert line.Length == 22
    cad.run_lisp.assert_not_called()


def test_lengthen_modes_and_endpoint_ownership(cad):
    line = cad.doc.ModelSpace["A"]
    for mode, value, end, a, b in (
        ("delta", 4, "start", -4, 20),
        ("percent", 50, "end", -4, 8),
        ("total", 6, "both", -1, 5),
    ):
        result = edit_tools.lengthen_entity("A", mode, value, end)
        assert not failure_message(result)
        assert line.StartPoint[0] == a and line.EndPoint[0] == b
    assert failure_message(edit_tools.lengthen_entity("A", "total", -1))
    assert failure_message(edit_tools.lengthen_entity("A", "delta", 1, "invalid"))
    assert line.Length == 6
    cad.run_lisp.assert_not_called()


def test_arc_lengthen_uses_a_localized_pick(cad):
    arc = SimpleNamespace(ObjectName="AcDbArc", Center=(0, 0, 0), Radius=10, StartAngle=0, EndAngle=1, ArcLength=10)
    cad.doc.ModelSpace["A"] = arc

    def lengthen(_):
        arc.StartAngle, arc.ArcLength = -0.2, 12
        return {"success": True}

    cad.run_lisp.side_effect = lengthen
    assert not failure_message(edit_tools.lengthen_entity("A", "delta", 2, "start"))
    text = _closed_command(cad, "LENGTHEN")
    assert '"_DE" 2' in text and "0.001" in text and "0.999" not in text


@pytest.mark.parametrize(
    ("points", "count"),
    [
        ([[[0, 0], [1, 1]]], 1),
        ([[0, 0, 1, 1], [1, 0, 3, 1]], 2),
        ([[0, 0, 0], [1, 1, 0], [1, 0, 0], [3, 1, 0]], 2),
        ([[[0, 0, 0], [1, 1, 0]], [[1, 0, 0], [2, 1, 0]], [[0, 1, 0], [1, 1, 1]]], 3),
    ],
)
def test_align_responds_to_the_scale_prompt_only_for_two_pairs(cad, points, count):
    def move(_):
        cad.doc.ModelSpace["A"].StartPoint = (1, 1, 0)
        return {"success": True}

    cad.run_lisp.side_effect = move
    result = edit_tools.align_entities(["A"], points)
    assert not failure_message(result)
    assert result.fields["points_used"] == count
    text = _closed_command(cad, "ALIGN")
    assert ('"_Y"' in text) == (count == 2)


@pytest.mark.parametrize(
    ("tool", "args", "command"),
    [
        (edit_tools.chamfer_polyline, (2, 3), "CHAMFER"),
        (edit_tools.fillet_polyline, (2,), "FILLET"),
    ],
)
def test_polyline_corners_require_planar_geometry_and_changed_vertices(cad, tool, args, command):
    assert failure_message(tool("A", *args))
    cad.run_lisp.assert_not_called()
    poly = cad.doc.ModelSpace["A"] = SimpleNamespace(
        ObjectName="AcDbPolyline", Coordinates=(0, 0, 5, 0, 5, 5), Length=10
    )
    assert failure_message(tool("A", *args))
    assert '"_P" (handent "A")' in _closed_command(cad, command)

    def corner(_):
        poly.Coordinates = (0, 0, 3, 0, 5, 2, 5, 5)
        return {"success": True}

    cad.run_lisp.side_effect = corner
    assert output_handles(tool("A", *args)) == ["A"]


def test_stretch_verifies_selection_and_deletes_temporary_set(cad):
    selection = Mock(Count=1)
    selection.Item.return_value = cad.doc.ModelSpace["A"]
    cad.doc.SelectionSets = Mock()
    cad.doc.SelectionSets.Add.return_value = selection

    def stretch(_):
        selection.Item.return_value.EndPoint = (24, 0, 0)
        return {"success": True}

    cad.run_lisp.side_effect = stretch
    result = edit_tools.stretch_entities(21, 1, 19, -1, 0, 0, to_x=4)
    assert not failure_message(result)
    selection.Delete.assert_called_once()
    assert '"_C"' in _closed_command(cad, "STRETCH")
    assert cad.doc.ModelSpace["B"].Length == 15
