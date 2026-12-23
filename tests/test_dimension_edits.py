"""Isolated AutoCAD ActiveX dimension and annotation contracts. No document is opened."""

import asyncio
import json
from math import dist, isclose, pi, radians, tau
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src import cad_controller
from src.cad_tools import dimension_tools as dims
from src.cad_tools import text_tools
from src.cad_understanding.plan_contract import argument_errors
from src.document_scope import document_scope


class Entity(SimpleNamespace):
    def Update(self):
        self.updated = True


@pytest.mark.parametrize("text", ["a\x00b", "x" * 257])
def test_plan_rejects_unsupported_native_overrides_before_a_write(text):
    assert argument_errors("set_dimension_text_override", {"handle": "A", "text": text}, 0)
    assert not argument_errors("set_dimension_text_override", {"handle": "A", "text": ""}, 0)


@pytest.fixture
def drawing(monkeypatch):
    objects = []
    space = SimpleNamespace(Count=0, Item=lambda i: objects[i])
    doc = SimpleNamespace(
        ModelSpace=space,
        HandleToObject=lambda handle: next(obj for obj in objects if obj.Handle == handle.upper()),
        GetVariable=lambda name: {"DIMSCALE": 2, "DIMDLI": 4, "DIMLFAC": 1}[name],
    )
    ctrl = object.__new__(cad_controller.CADController)
    ctrl.doc = doc
    ctrl.acad = SimpleNamespace(ActiveDocument=doc, Documents=SimpleNamespace(Count=1))
    ctrl._get_active_autocad = MagicMock(side_effect=AssertionError("Offline fixture must not attach to AutoCAD"))
    ctrl._record_write = MagicMock()
    ctrl.send_command = MagicMock(side_effect=AssertionError("No interactive commands"))
    ctrl.run_lisp = MagicMock(side_effect=AssertionError("No interactive commands"))

    def entity(kind="AcDbAlignedDimension", **params):
        obj = Entity(Handle=f"{len(objects) + 10:X}", ObjectName=kind, **params)
        objects.append(obj)
        space.Count = len(objects)
        return obj

    def dimension(first, second, text, angle=None):
        return entity(
            "AcDbAlignedDimension" if angle is None else "AcDbRotatedDimension",
            Measurement=dist(first, second) if angle is None else abs(second[0] - first[0]),
            TextOverride="",
            TextMovement=0,
            TextPosition=text,
            ExtLine1Point=first,
            ExtLine2Point=second,
            LinearScaleFactor=1,
            Rotation=angle or 0.0,
        )

    space.AddDimAligned = dimension
    space.AddDimRotated = dimension
    monkeypatch.setattr(cad_controller, "to_variant_point", lambda *pt: tuple(pt))
    monkeypatch.setattr(cad_controller, "to_variant_array", lambda data: tuple(data))
    monkeypatch.setattr(dims, "to_variant_point", lambda *pt: tuple(pt))
    monkeypatch.setattr(dims, "ctrl", ctrl)
    monkeypatch.setattr(text_tools, "ctrl", ctrl)
    return SimpleNamespace(ctrl=ctrl, add=entity, doc=doc, objects=objects)


@pytest.mark.parametrize(
    "kind",
    [
        "AcDbAlignedDimension",
        "AcDbRotatedDimension",
        "AcDb2LineAngularDimension",
        "AcDb3PointAngularDimension",
        "AcDbRadialDimension",
        "AcDbRadialDimensionLarge",
        "AcDbDiametricDimension",
        "AcDbArcDimension",
        "AcDbOrdinateDimension",
    ],
)
def test_edit_measurement_survives_overrides_and_movement(drawing, kind):
    dim = drawing.add(kind, Measurement=12.5, TextOverride="", TextMovement=0, TextPosition=(5, 1, 0))
    for text in ("参考 <>", "2×%%c25", ""):
        result = dims.set_dimension_text_override("a", text)
        assert result.ok, result
        assert result.fields["text_override"] == text == dim.TextOverride
        assert result.fields["measurement"] == dim.Measurement == 12.5
    result = dims.set_dimension_text_position("A", 4, 6, 2)
    assert result.ok, result
    assert dim.TextMovement == 2 and dim.TextPosition == (4, 6, 2)
    assert dim.updated and dim.TextOverride == ""


@pytest.mark.parametrize("mode", [1, 2])
def test_moving_independent_dimension_text_never_sets_its_leader_mode(drawing, mode):
    class IndependentDimension(Entity):
        def __setattr__(self, key, value):
            if key == "TextMovement":
                raise AssertionError("Existing independent movement must be preserved")
            super().__setattr__(key, value)

    dim = IndependentDimension(
        Handle="A", ObjectName="AcDbAlignedDimension", Measurement=25, TextMovement=mode,
        TextOverride="REF <>", TextPosition=(34, 12, 0),
    )
    drawing.objects.append(dim)
    result = dims.set_dimension_text_position("A", 39, 13)
    assert result.ok and not result.fields["existing"]
    assert result.fields["text_movement"] == dim.TextMovement == mode
    assert result.fields["text_position"] == [39, 13, 0]
    assert result.fields["text_override"] == dim.TextOverride == "REF <>"
    assert f"text_movement: {mode}" in result
    drawing.ctrl._record_write.assert_called_once()


@pytest.mark.parametrize("mode", [0, 1, 2])
def test_same_native_point_does_not_write_or_change_undo_ownership(drawing, mode):
    point = (34.0000000001, 12, 0)
    dim = drawing.add(Measurement=25, TextOverride="REF <>", TextMovement=mode, TextPosition=point)
    stale = MagicMock()
    with document_scope(invalidate=stale):
        result = dims.set_dimension_text_position("A", *point)
    assert result.ok and result.fields["existing"]
    assert result.fields["text_position"] == list(point)
    assert result.fields["text_movement"] == dim.TextMovement == mode
    assert not hasattr(dim, "updated")
    drawing.ctrl._record_write.assert_not_called()
    stale.assert_not_called()


@pytest.mark.parametrize("moving", [False, True])
@pytest.mark.parametrize("initial", [0, 1, 2])
@pytest.mark.parametrize("with_leader", [None, True, False])
def test_leader_policy_writes_only_the_requested_native_differences(drawing, moving, initial, with_leader):
    calls = []

    class TrackedDimension(Entity):
        def __setattr__(self, key, value):
            if key in ("TextMovement", "TextPosition"):
                calls.append((key, value))
            super().__setattr__(key, value)

    start = (40, 12, 0)
    dim = TrackedDimension(
        Handle="A", ObjectName="AcDbAlignedDimension", Measurement=40, TextMovement=initial,
        TextPosition=start, TextOverride="REF <>", StyleName="ISO-25", DimLinePoint=(40, 8, 0),
        ExtLine1Point=(0, 0, 0), ExtLine2Point=(40, 0, 0),
    )
    drawing.objects.append(dim)
    destination = (55, 20, 0) if moving else start
    expected = {True: 1, False: 2, None: (2 if moving and initial == 0 else initial)}[with_leader]
    expected_calls = [] if expected == initial else [("TextMovement", expected)]
    if moving:
        expected_calls.append(("TextPosition", destination))
    result = dims.set_dimension_text_position("A", *destination, with_leader=with_leader)
    assert result.ok and result.fields["existing"] == (not expected_calls)
    assert result.fields["text_movement"] == dim.TextMovement == expected
    assert result.fields["text_position"] == list(destination)
    assert result.fields["measurement"] == 40 and result.fields["text_override"] == "REF <>"
    assert dim.DimLinePoint == (40, 8, 0) and dim.StyleName == "ISO-25"
    assert calls == expected_calls and bool(expected_calls) == hasattr(dim, "updated")
    assert drawing.ctrl._record_write.call_count == len(expected_calls)
    assert not argument_errors(
        "set_dimension_text_position", {"handle": "A", "text_x": 55, "text_y": 20, "with_leader": with_leader}, 0
    )


@pytest.mark.parametrize("invalid", [1, 0, "true", "false", "", [], {}])
def test_leader_mode_rejects_implicit_boolean_conversion(drawing, invalid):
    drawing.ctrl.get_dimension_properties = MagicMock()
    args = {"handle": "A", "text_x": 55, "text_y": 20, "with_leader": invalid}
    result = dims.set_dimension_text_position(**args)
    assert not result.ok and "with_leader" in result
    assert argument_errors("set_dimension_text_position", args, 0)
    drawing.ctrl.get_dimension_properties.assert_not_called()
    drawing.ctrl._record_write.assert_not_called()


def test_public_mcp_toggles_and_rechecks_the_same_dimension_handle(drawing):
    from mcp import Client

    from src import server

    dim = drawing.add(Measurement=80, TextOverride="REF <>", TextMovement=0, TextPosition=(40, 12, 0))

    async def run():
        async with Client(server.mcp, mode="2026-07-28") as client:
            tool = "set_dimension_text_position"
            for x, option, mode, existing in [
                (112, {"with_leader": True}, 1, False),
                (125, {}, 1, False),
                (125, {"with_leader": False}, 2, False),
                (125, {"with_leader": True}, 1, False),
                (125, {"with_leader": True}, 1, True),
            ]:
                args = {"handle": dim.Handle, "text_x": x, "text_y": 43, **option}
                result = await client.call_tool(tool, args)
                assert not result.is_error
                assert f"existing: {existing}" in result.content[0].text
                read = await client.call_tool("get_dimension_measurement", {"handle": dim.Handle})
                state = json.loads(read.content[0].text)
                assert state["measurement"] == 80 and state["text_override"] == "REF <>"
                assert state["text_position"] == [x, 43, 0] and state["text_movement"] == mode
            for invalid in (0, "false"):
                denied = await client.call_tool(tool, {**args, "with_leader": invalid, "text_x": 90})
                assert denied.is_error and dim.TextMovement == 1 and dim.TextPosition == (125, 43, 0)

    asyncio.run(run())


@pytest.mark.parametrize(
    "drift",
    [
        {"TextMovement": 2},
        {"TextPosition": (55, 22, 0)},
        {"Measurement": 42},
        {"DimLinePoint": (40, 9, 0)},
        {"StyleName": "Other"},
        {"TextOverride": ""},
    ],
)
def test_leader_only_change_rejects_other_native_changes(drawing, drift):
    dim = drawing.add(
        Measurement=40, TextOverride="REF <>", TextPosition=(55, 20, 0), TextMovement=2,
        ExtLine1Point=(0, 0, 0), ExtLine2Point=(40, 0, 0), DimLinePoint=(40, 8, 0), StyleName="ISO-25",
    )
    dim.Update = lambda: vars(dim).update(drift)
    result = dims.set_dimension_text_position("A", 55, 20, with_leader=True)
    assert not result.ok and "Inspect" in result
    drawing.ctrl._record_write.assert_called_once()


@pytest.mark.parametrize("ignored", [False, True])
def test_subnanounit_move_uses_native_doubles_and_detects_an_ignored_write(drawing, ignored):
    original = (34.0000000001, 12, 0)
    target = (34, 12, 0)
    dim = drawing.add(Measurement=25, TextOverride="REF <>", TextMovement=0, TextPosition=original)
    if ignored:
        dim.Update = lambda: setattr(dim, "TextPosition", original)
    result = dims.set_dimension_text_position("A", *target)
    assert dim.TextMovement == 2
    if ignored:
        assert not result.ok and "position" in result and "Inspect" in result
    else:
        assert result.ok and result.fields["text_movement"] == 2
        assert dim.TextPosition == target and result.fields["text_position"] == list(target)


@pytest.mark.parametrize("mode", [-1, 3, True, False, 1.0, "2"])
def test_invalid_native_movement_never_becomes_a_write(drawing, mode):
    dim = drawing.add(Measurement=25, TextMovement=mode, TextPosition=(34, 12, 0), TextOverride="")
    result = dims.set_dimension_text_position("A", 39, 13)
    assert not result.ok and "TextMovement" in result
    assert dim.TextPosition == (34, 12, 0) and not hasattr(dim, "updated")
    drawing.ctrl._record_write.assert_not_called()


def test_ignored_movement_change_stops_before_moving_the_dimension_line(drawing):
    class LockedMode(Entity):
        TextMovement = property(lambda self: 0, lambda self, value: None)

    dim = LockedMode(Handle="A", ObjectName="AcDbAlignedDimension", Measurement=25, TextPosition=(34, 12, 0))
    drawing.objects.append(dim)
    result = dims.set_dimension_text_position("A", 39, 13)
    assert not result.ok and "TextPosition was not written" in result
    assert dim.TextPosition == (34, 12, 0) and not hasattr(dim, "updated")


@pytest.mark.parametrize("edit", ["override", "position"])
@pytest.mark.parametrize("drift", [2, True, None])
def test_update_cannot_silently_drop_a_dimension_leader(drawing, edit, drift):
    dim = drawing.add(Measurement=25, TextOverride="REF <>", TextMovement=1, TextPosition=(34, 12, 0))
    dim.Update = lambda: setattr(dim, "TextMovement", drift)
    if edit == "position":
        result = dims.set_dimension_text_position("A", 39, 13)
    else:
        result = dims.set_dimension_text_override("A", "")
    assert not result.ok and "TextMovement" in result and "Inspect" in result


def test_exact_override_clear_placeholder_and_whitespace_preserve_leader(drawing):
    dim = drawing.add(Measurement=25, TextMovement=1, TextOverride="", TextPosition=(34, 12, 0))
    clear = dims.set_dimension_text_override("A", "")
    assert clear.ok and clear.fields["existing"] and clear.fields["text_override"] == ""
    drawing.ctrl._record_write.assert_not_called()
    for text in ("<>", " ", "4×%%c<>±0.02", r"<>\X参考", ""):
        result = dims.set_dimension_text_override("A", text)
        assert result.ok and not result.fields["existing"]
        assert result.fields["text_override"] == dim.TextOverride == text
        assert result.fields["text_movement"] == dim.TextMovement == 1
        assert result.fields["measurement"] == 25
    assert drawing.ctrl._record_write.call_count == 5


def test_refuses_missing_or_non_dimension_and_incorrect_com_identity_before_writing(drawing):
    line = drawing.add("AcDbLine", Measurement=6, TextOverride="original")
    assert not dims.get_dimension_measurement(line.Handle).ok
    assert not dims.set_dimension_text_override(line.Handle, "NO").ok
    assert not dims.set_dimension_text_position("F", 1, 2).ok
    drawing.doc.HandleToObject = lambda _: line
    line.ObjectName = "AcDbAlignedDimension"
    assert not dims.set_dimension_text_override("B", "NO").ok
    assert not dims.set_dimension_text_override("A", "x" * 257).ok
    assert not dims.set_dimension_text_position("A", float("nan"), 0).ok
    assert line.TextOverride == "original"
    drawing.ctrl._record_write.assert_not_called()


@pytest.mark.parametrize("missing", ["TextPosition", "TextMovement", "Measurement"])
def test_missing_position_capability_fails_before_first_write(drawing, missing):
    dim = drawing.add(Measurement=3, TextPosition=(0, 0, 0), TextMovement=0)
    delattr(dim, missing)
    assert not dims.set_dimension_text_position("A", 1, 2).ok
    drawing.ctrl._record_write.assert_not_called()


@pytest.mark.parametrize(
    "drift",
    [
        {"Measurement": 19},
        {"TextMovement": 1},
        {"TextPosition": (5, 6, 2)},
        {"TextOverride": "changed"},
    ],
)
def test_position_rejects_a_native_update_that_changed_another_property(drawing, drift):
    dim = drawing.add(Measurement=3, TextPosition=(0, 0, 0), TextMovement=0, TextOverride="<> mm")
    dim.Update = lambda: vars(dim).update(drift)
    result = dims.set_dimension_text_position("A", 5, 6)
    assert not result.ok
    assert "Inspect" in result
    drawing.ctrl._record_write.assert_called()


def test_override_readback_fails_after_normalization(drawing):
    dim = drawing.add(Measurement=3, TextOverride="")
    dim.Update = lambda: setattr(dim, "TextOverride", "truncated")
    assert not dims.set_dimension_text_override("A", "<> mm").ok
    drawing.ctrl._record_write.assert_called_once()


@pytest.mark.parametrize("property_name", [
    "TextOverride", "TextMovement", "TextPosition", "Alignment", "AttachmentPoint", "TextString", "StyleName",
])
def test_lost_first_setter_reply_invalidates_scan_without_claiming_undo(drawing, property_name):
    class LostReply(Entity):
        def __setattr__(self, name, value):
            super().__setattr__(name, value)
            if name == property_name:
                self.applied = True
                raise RuntimeError("lost reply")

    operation = {
        "TextOverride": lambda: dims.set_dimension_text_override("A", "REF <>"),
        "TextMovement": lambda: dims.set_dimension_text_position("A", 7, 8),
        "TextPosition": lambda: dims.set_dimension_text_position("A", 7, 8),
        "Alignment": lambda: dims.set_text_alignment("A", 2, 7, 8),
        "AttachmentPoint": lambda: dims.set_text_alignment("A", 2, 7, 8),
        "TextString": lambda: dims.set_text_properties("A", text="After"),
        "StyleName": lambda: dims.set_text_properties("A", style_name="StyleB"),
    }
    kind = ("AcDbAlignedDimension" if property_name in {"TextOverride", "TextMovement", "TextPosition"}
            else "AcDbMText" if property_name == "AttachmentPoint" else "AcDbText")
    target = LostReply(Handle="A", ObjectName=kind, Measurement=6, TextOverride="", TextPosition=(3, 1, 0),
                       TextMovement=2 if property_name == "TextPosition" else 0,
                       Alignment=0, AttachmentPoint=1, InsertionPoint=(0, 0, 0))
    drawing.objects.append(target)
    invalidate = MagicMock()
    with document_scope(invalidate=invalidate):
        result = operation[property_name]()
    assert target.applied and not result.ok and "lost reply" in result
    assert "Inspect" in result
    invalidate.assert_called_once()
    drawing.ctrl._record_write.assert_not_called()


def test_override_rejects_translated_definition_points_even_if_distance_is_unchanged(drawing):
    dim = drawing.doc.ModelSpace.AddDimAligned((0, 0, 0), (10, 0, 0), (5, 3, 0))

    def move():
        dim.ExtLine1Point, dim.ExtLine2Point = (1, 0, 0), (11, 0, 0)

    dim.Update = move
    result = dims.set_dimension_text_override("A", "REF <>")
    assert not result.ok and "geometry changed" in result


def test_native_chain_uses_the_correct_extension_origin_and_drawing_spacing(drawing):
    base = dims.add_linear_dimension(0, 0, 20, 0, 10, 8)
    assert base.ok
    continuation = dims.add_continue_dimension(40, 0)
    baseline = dims.add_baseline_dimension(60, 0, base_handle=base.fields["handle"])
    assert continuation.fields["measurement"] == 20
    assert baseline.fields["measurement"] == 60
    assert drawing.objects[1].ExtLine1Point == (20, 0, 0)
    assert drawing.objects[1].TextPosition == (30, 8, 0)
    assert drawing.objects[2].ExtLine1Point == (0, 0, 0)
    assert drawing.objects[2].TextPosition == (30, 16, 0)
    projected = dims.add_continue_dimension(70, 5, base_handle="A")
    assert projected.ok and projected.fields["measurement"] == 50
    assert drawing.objects[-1].ObjectName == "AcDbRotatedDimension"
    drawing.ctrl.send_command.assert_not_called()
    drawing.ctrl.run_lisp.assert_not_called()


def test_diagonal_baseline_places_text_on_same_side_of_axis(drawing):
    assert dims.add_linear_dimension(0, 0, 3, 4, 5.5, -1).ok
    assert dims.add_baseline_dimension(6, 8).ok
    dim = drawing.objects[-1]
    assert dim.TextPosition == pytest.approx((3 + 13 * 0.8, 4 - 13 * 0.6, 0))
    assert isclose(dim.Measurement, 10)


def test_displaced_annotation_text_does_not_shift_the_continuation_line(drawing):
    create = drawing.doc.ModelSpace.AddDimAligned

    def above_line(start, end, line):
        return create(start, end, (line[0], line[1] + 1.875, line[2]))

    drawing.doc.ModelSpace.AddDimAligned = above_line
    base = dims.add_linear_dimension(0, 0, 40, 0, 20, 8)
    assert base.ok and dims.add_continue_dimension(60, 0).ok
    assert dims.add_baseline_dimension(70, 0, base_handle="A").ok
    assert [obj.TextPosition[1] for obj in drawing.objects] == [9.875, 9.875, 17.875]
    assert dims.set_dimension_text_position("A", 45, 25).ok
    assert dims.add_continue_dimension(80, 0, base_handle="A").ok
    assert drawing.objects[-1].TextPosition[1] == 9.875


def test_moved_text_with_a_leader_keeps_the_original_continuation_line(drawing):
    assert dims.add_linear_dimension(0, 0, 40, 0, 20, 8).ok
    drawing.objects[0].TextMovement = 1
    result = dims.set_dimension_text_position("A", 45, 25)
    assert result.ok and result.fields["text_movement"] == 1
    assert dims.add_continue_dimension(60, 0, base_handle="A").ok
    assert drawing.objects[-1].TextPosition == (50, 8, 0)


def test_stale_or_unknown_dimension_lines_are_not_guessed_from_text(drawing):
    assert dims.add_linear_dimension(0, 0, 40, 0, 20, 8).ok
    drawing.objects[0].ExtLine1Point = (0, 2, 0)
    assert not dims.add_continue_dimension(60, 0).ok
    external = drawing.doc.ModelSpace.AddDimAligned((0, 0, 0), (40, 0, 0), (20, 8, 0))
    assert not dims.add_baseline_dimension(60, 0, base_handle=external.Handle).ok
    external.DimLinePoint = (20, 6, 0)
    assert dims.add_continue_dimension(75, 0, base_handle=external.Handle).ok
    assert drawing.objects[-1].TextPosition == (57.5, 6, 0)


def test_per_document_chain_context_refuses_ambiguous_or_stale_bases(drawing):
    assert not dims.add_baseline_dimension(4, 0).ok
    assert dims.add_linear_dimension(0, 0, 3, 0, 1.5, 1).ok
    assert not dims.add_continue_dimension(3, 0).ok
    assert not dims.add_continue_dimension(4, 0, z=1).ok
    drawing.add("AcDbLine")
    assert not dims.add_continue_dimension(5, 0).ok
    assert not dims.add_continue_dimension(5, 0, base_handle="B").ok
    drawing.ctrl.acad.ActiveDocument = SimpleNamespace(Name="Other")
    assert not dims.add_baseline_dimension(4, 0).ok
    assert len(drawing.objects) == 2
    drawing.ctrl.send_command.assert_not_called()


@pytest.mark.parametrize(
    "method, com_method",
    [
        (dims.add_arc_dimension, "AddDimArc"),
        (dims.add_3point_angular_dimension, "AddDim3PointAngular"),
    ],
)
def test_creation_checks_arc_and_three_point_readback(drawing, method, com_method):
    kind = "AcDbArcDimension" if com_method == "AddDimArc" else "AcDb3PointAngularDimension"
    setattr(drawing.doc.ModelSpace, com_method, lambda *args: drawing.add(kind, Measurement=pi / 2))
    assert method(0, 0, 1, 0, 0, 1, 1, 1).fields["measurement"] == pytest.approx(pi / 2)
    setattr(drawing.doc.ModelSpace, com_method, lambda *args: drawing.add(kind))
    assert not method(0, 0, 1, 0, 0, 1, 1, 1).ok


@pytest.mark.parametrize("failure", ["translated", "different_type"])
def test_creation_rejects_an_equal_length_dimension_on_other_origins(drawing, failure):
    dim = drawing.add(
        Measurement=10,
        LinearScaleFactor=1,
        ExtLine1Point=(0, 0, 0),
        ExtLine2Point=(10, 0, 0),
    )
    if failure == "translated":
        dim.ExtLine1Point, dim.ExtLine2Point = (100, 0, 0), (110, 0, 0)
    else:
        dim.ObjectName = "AcDbRadialDimension"
    drawing.doc.ModelSpace.AddDimAligned = MagicMock(return_value=dim)
    result = dims.add_linear_dimension(0, 0, 10, 0, 5, 2)
    assert not result.ok and "readback mismatch" in result and dim.Handle in result
    drawing.doc.ModelSpace.AddDimAligned.assert_called_once()
    assert not hasattr(drawing.ctrl, "_aligned_dimensions")


def test_creation_accepts_rotated_dimensions_without_optional_extension_points(drawing):
    drawing.doc.ModelSpace.AddDimRotated = lambda *_: drawing.add(
        "AcDbRotatedDimension", Measurement=35, LinearScaleFactor=1
    )
    assert dims.add_rotated_dimension(0, 30, 35, 34, 17, 42, 0).ok


@pytest.mark.parametrize(
    "method, native, kind, measurement",
    [
        (dims.add_angular_dimension, "AddDimAngular", "AcDb2LineAngularDimension", 2 * pi / 3),
        (dims.add_3point_angular_dimension, "AddDim3PointAngular", "AcDb3PointAngularDimension", 5 * pi / 3),
    ],
)
def test_angular_creation_allows_native_sectors_but_not_an_unrelated_angle(drawing, method, native, kind, measurement):
    dim = drawing.add(kind, Measurement=measurement)
    setattr(drawing.doc.ModelSpace, native, lambda *_: dim)
    # 60 degrees. A pair of lines can give the supplement, three rays' points the reflex arc.
    points = (0, 0, 1, 0, 1, 3**0.5, -3, -4)
    assert method(*points).ok
    dim.Measurement = 0.1
    result = method(*points)
    assert not result.ok and "readback mismatch" in result


@pytest.mark.parametrize("sweep", [pi / 2, 3 * pi / 2])
def test_arc_creation_uses_entity_scale_and_checks_the_center(drawing, sweep):
    dim = drawing.add(
        "AcDbArcDimension",
        Center=(0, 0, 0),
        Measurement=sweep * 10 * 2,
        LinearScaleFactor=2,
        ExtLine1Point=(0, 10, 0),
        ExtLine2Point=(10, 0, 0),
    )
    drawing.doc.ModelSpace.AddDimArc = lambda *_: dim
    args = (0, 0, 10, 0, 0, 10, 9, 9)
    assert dims.add_arc_dimension(*args).ok
    dim.Center = (1, 0, 0)
    assert not dims.add_arc_dimension(*args).ok
    dim.Center = (0, 0, 0)
    dim.Measurement = 123
    assert not dims.add_arc_dimension(*args).ok


@pytest.mark.parametrize(
    "kind, geometry, equivalent",
    [
        ("AcDbAlignedDimension", {"ExtLine1Point": (0, 0, 0), "ExtLine2Point": (10, 0, 0)}, (9, 2, 0)),
        ("AcDbRotatedDimension", {"Rotation": pi / 4}, (8, 5, 0)),
        ("AcDbArcDimension", {"Center": (0, 0, 0)}, (2, 5, 0)),
    ],
)
def test_label_repositioning_must_preserve_the_native_line_or_arc(drawing, kind, geometry, equivalent):
    dim = drawing.add(
        kind,
        Measurement=10,
        DimLinePoint=(5, 2, 0),
        TextPosition=(5, 2, 0),
        TextMovement=0,
        **geometry,
    )
    dim.Update = lambda: setattr(dim, "DimLinePoint", equivalent)
    assert dims.set_dimension_text_position(dim.Handle, 5, 8).ok
    dim.Update = lambda: setattr(dim, "DimLinePoint", (5, 73, 0))
    result = dims.set_dimension_text_position(dim.Handle, 5, 4)
    assert not result.ok and "dimension_line_point" in result


def test_text_alignment_uses_correct_wcs_property_and_fit_keeps_first_point(drawing):
    text = drawing.add("AcDbText", Alignment=0, InsertionPoint=(1, 2, 0))
    assert dims.set_text_alignment("A", 0, 3, 4).ok
    assert text.InsertionPoint == (3, 4, 0) and not hasattr(text, "TextAlignmentPoint")
    assert not dims.set_text_alignment("A", 5, 3, 4).ok
    assert dims.set_text_alignment("A", 5, 8, 4).ok
    assert text.InsertionPoint == (3, 4, 0) and text.TextAlignmentPoint == (8, 4, 0)
    assert dims.set_text_alignment("A", 10, 10, 5).ok
    assert text.TextAlignmentPoint == (10, 5, 0)


def test_multiline_attachment_and_style_do_not_use_single_line_only_properties(drawing):
    mt = drawing.add("AcDbMText", AttachmentPoint=1, InsertionPoint=(1, 2, 0), StyleName="A")
    assert not dims.set_text_properties("A", style_name="TARGET", scale_factor=1.2).ok
    assert not dims.set_text_alignment("A", 3, 1, 4).ok
    assert mt.StyleName == "A"
    drawing.ctrl._record_write.assert_not_called()
    assert dims.set_text_alignment("A", 10, 10, 20).ok
    assert mt.AttachmentPoint == 5 and mt.InsertionPoint == (10, 20, 0)
    assert dims.set_text_alignment("A", 2).ok and mt.AttachmentPoint == 6
    assert dims.set_text_properties("A", style_name="TARGET").ok and mt.StyleName == "TARGET"
    assert not hasattr(mt, "Alignment") and not hasattr(mt, "TextAlignmentPoint")


def test_oblique_angle_accepts_native_positive_equivalent_and_rejects_invalid_input(drawing):
    text = drawing.add("AcDbText")
    text.Update = lambda: setattr(text, "ObliqueAngle", text.ObliqueAngle % tau)
    assert not dims.set_text_properties("A", oblique_angle=86).ok
    assert not dims.set_text_properties("A", scale_factor=0).ok
    assert not dims.set_text_alignment("A", 2, 4).ok
    assert not dims.set_text_alignment("A", 15).ok
    drawing.ctrl._record_write.assert_not_called()
    assert dims.set_text_properties("A", oblique_angle=-15, scale_factor=0.8).ok
    assert text.ObliqueAngle == pytest.approx(radians(345))
    assert text.ScaleFactor == 0.8


@pytest.mark.parametrize("changes", [
    {}, {"text": " "}, {"text": "A\x00B"}, {"style_name": "\t"}, {"style_name": "A", "text": "one\ntwo"},
    {"style_name": "B", "text": "x" * 257}, {"scale_factor": float("inf")}, {"oblique_angle": float("nan")},
])
def test_invalid_text_edit_never_applies_even_the_valid_properties(drawing, changes):
    text = drawing.add("AcDbText", TextString="original", StyleName="Style")
    assert not dims.set_text_properties("A", **changes).ok
    assert (text.TextString, text.StyleName) == ("original", "Style")
    drawing.ctrl._record_write.assert_not_called()


@pytest.mark.parametrize("ignored", ["StyleName", "TextString", "ScaleFactor", "ObliqueAngle"])
def test_text_update_checks_every_requested_property_during_a_batch(drawing, ignored):
    original = dict(StyleName="Original", TextString="Original", ObliqueAngle=0, ScaleFactor=1)
    text = drawing.add("AcDbText", **original)
    text.Update = lambda: setattr(text, ignored, original[ignored])
    result = dims.set_text_properties("A", style_name="Target", text="新文字", oblique_angle=20, scale_factor=0.75)
    assert not result.ok and ignored in result
    drawing.ctrl._record_write.assert_called()


@pytest.mark.parametrize("action", ["text", "alignment"])
@pytest.mark.parametrize("change", ["document", "identity", "erased"])
def test_text_edit_rechecks_document_and_target_after_native_update(drawing, action, change):
    text = drawing.add("AcDbText", InsertionPoint=(3, 4, 0), Alignment=0, TextString="before")

    def switch():
        if change == "document":
            drawing.ctrl.acad.ActiveDocument = SimpleNamespace()
        elif change == "identity":
            text.ObjectName = "AcDbMText"
        else:
            drawing.objects.clear()

    text.Update = switch
    result = (dims.set_text_properties("A", text="after") if action == "text"
              else dims.set_text_alignment("A", 1, 4, 5))
    assert not result.ok and "Inspect" in result


@pytest.mark.parametrize("kind,drift", [
    ("AcDbText", {"Alignment": 0}), ("AcDbText", {"TextAlignmentPoint": (1, 0, 0)}),
    ("AcDbText", {"InsertionPoint": (7, 0, 0)}), ("AcDbMText", {"AttachmentPoint": 1}),
    ("AcDbMText", {"InsertionPoint": (7, 0, 0)}),
])
def test_alignment_checks_both_endpoints_and_the_native_mode(drawing, kind, drift):
    target = drawing.add(kind, InsertionPoint=(0, 0, 0), Alignment=0, AttachmentPoint=1)
    target.Update = lambda: vars(target).update(drift)
    assert not dims.set_text_alignment("A", 5 if kind == "AcDbText" else 4, 8, 6).ok
    assert not dims.set_text_alignment("A", 2, float("inf"), 3).ok


@pytest.mark.parametrize("mode", [0, 4])
def test_alignment_keeps_the_existing_reference_when_no_new_anchor_is_supplied(drawing, mode):
    target = drawing.add("AcDbText", InsertionPoint=(1, 2, 0), Alignment=mode, TextAlignmentPoint=(3, 4, 0))
    assert dims.set_text_alignment("A", 1).ok
    assert target.TextAlignmentPoint == ((1, 2, 0) if mode == 0 else (3, 4, 0))


def test_replace_text_detects_partial_write_and_never_expands_empty_search(drawing, monkeypatch):
    normal = drawing.add("AcDbText", TextString="before")
    locked = drawing.add("AcDbMText", TextString="before" * 50)
    selection = MagicMock(Count=2)
    selection.__iter__.return_value = [normal, locked]
    monkeypatch.setattr(drawing.ctrl, "_wait_quiescent", lambda **kwargs: True)
    monkeypatch.setattr(drawing.ctrl, "create_selection_set", lambda name: selection)
    assert not text_tools.replace_text("", "all").ok
    result = text_tools.replace_text("before", "changed")
    assert not result.ok and "Verified 1" in result and "B" in result
    assert normal.TextString == "changed" and locked.TextString == "before" * 50
    selection.Delete.assert_called_once()
    drawing.ctrl._record_write.assert_called_once()


def test_leader_receives_a_native_mtext_object(drawing):
    space = drawing.doc.ModelSpace
    space.AddMText = lambda point, width, body: drawing.add("AcDbMText", TextString=body, InsertionPoint=point)
    space.AddLeader = lambda points, note, kind: drawing.add("AcDbLeader", Annotation=note)
    result = text_tools.add_leader([[0, 0], [3, 5]], "note")
    assert result.ok
    note, leader = drawing.objects
    assert note.TextString == "note" and note.InsertionPoint == (3, 5, 0)
    assert leader.Annotation is note


@pytest.fixture
def qdim(drawing):
    doc = drawing.doc
    statuses = [0, 0]

    def variable(name):
        if name == "CMDACTIVE":
            return statuses.pop(0)
        return {"CVPORT": 2}[name]

    doc.GetVariable = variable
    doc.ModelSpace.ObjectID = 7
    first = drawing.add("AcDbLine", OwnerID=7)
    second = drawing.add("AcDbCircle", OwnerID=7)
    drawing.ctrl.run_lisp = MagicMock(return_value={"success": True})
    return SimpleNamespace(**vars(drawing), first=first, second=second, statuses=statuses)


@pytest.mark.parametrize(
    ("mode", "native_type"),
    [
        ("continuous", "AcDbRotatedDimension"),
        ("staggered", "AcDbRotatedDimension"),
        ("baseline", "AcDbRotatedDimension"),
        ("ordinate", "AcDbOrdinateDimension"),
        ("radius", "AcDbRadialDimension"),
        ("diameter", "AcDbDiametricDimension"),
    ],
)
def test_qdim_runs_a_complete_command_and_returns_actual_dimensions(qdim, mode, native_type):
    def run(expression):
        assert expression.count("(") == expression.count(")")
        assert '(command-s "._QDIM"' in expression
        assert f'"_{mode}" "_non" (trans (list 2 18 0) 0 1)' in expression
        assert expression.count('(handent "B")') == 1
        qdim.add(native_type, Measurement=15)
        return {"success": True}

    qdim.ctrl.run_lisp.side_effect = run
    result = dims.add_qdim(["B", "b"], mode, placement_x=2, placement_y=18)
    assert result.ok, result
    assert result.fields["handles"] == ["C"]
    qdim.ctrl.run_lisp.assert_called_once()
    assert not qdim.statuses


@pytest.mark.parametrize(
    ("handles", "mode", "point"),
    [
        ([], "continuous", 10),
        (["A"], "datum", 10),
        (["A"], "continuous", float("inf")),
        (["B"], "junk", 10),
        (["A"], "radius", 10),
        (["B"], "diameter", float("nan")),
        (['A"'], "continuous", 0),
        (["F"], "continuous", 10),
    ],
)
def test_qdim_refuses_invalid_inputs_before_dispatch(qdim, handles, mode, point):
    assert not dims.add_qdim(handles, mode, placement_y=point).ok
    qdim.ctrl.run_lisp.assert_not_called()


@pytest.mark.parametrize("failure", ["existing_dimension", "busy", "wrong_owner", "wrong_space"])
def test_qdim_rejects_edit_mode_or_unsafe_document(qdim, failure):
    if failure == "existing_dimension":
        qdim.first.ObjectName = "AcDbAlignedDimension"
    elif failure == "busy":
        qdim.statuses[0] = 1
    elif failure == "wrong_owner":
        qdim.first.OwnerID = 99
    else:
        qdim.doc.GetVariable = lambda name: 0 if name == "CMDACTIVE" else 1
    assert not dims.add_qdim(["A"]).ok
    qdim.ctrl.run_lisp.assert_not_called()


@pytest.mark.parametrize("failure", ["no_output", "wrong_type", "busy", "timeout", "no_measurement"])
def test_qdim_dispatch_alone_never_proves_success(qdim, failure):
    def run(_expression):
        if failure == "timeout":
            return {"success": False, "message": "timed out"}
        if failure == "busy":
            qdim.statuses[0] = 1
        if failure != "no_output":
            kind = "AcDbDiametricDimension" if failure == "wrong_type" else "AcDbRotatedDimension"
            qdim.add(kind, Measurement=None if failure == "no_measurement" else 12)
        return {"success": True}

    qdim.ctrl.run_lisp.side_effect = run
    result = dims.add_qdim(["A"])
    assert not result.ok, result
    qdim.ctrl.run_lisp.assert_called_once()


@pytest.mark.parametrize("viewport", [1, 2])
def test_wipeout_verifies_only_the_new_object_in_the_active_space(drawing, viewport):
    drawing.doc.GetVariable = lambda name: viewport if name == "CVPORT" else 0
    if viewport == 1:
        drawing.doc.PaperSpace = drawing.doc.ModelSpace
        drawing.doc.ModelSpace = None
    space = drawing.doc.PaperSpace if viewport == 1 else drawing.doc.ModelSpace
    space.Count = 120000
    space.Item = MagicMock(return_value=Entity(ObjectName="AcDbWipeout", Handle="A3"))

    def run(expression):
        assert '(command-s "._WIPEOUT"' in expression
        assert expression.count('"_non" (trans ') == 4
        space.Count += 1
        return {"success": True}

    drawing.ctrl.run_lisp.side_effect = run
    result = dims.draw_wipeout(0, 0, 12, 0, 12, 6, 0, 6)
    assert result.ok and result.fields == {"vertices": 4, "handle": "A3"}
    space.Item.assert_called_once_with(120000)
    drawing.ctrl._record_write.assert_called_once()


@pytest.mark.parametrize(
    "points", [(0, 0, 1, 1), (0, 0, 1, 1, 2, 2), (0, 0, 1, 1, 1, 2, 3), (0, 0, 1, 1, 0, float("nan"))]
)
def test_invalid_wipeout_never_dispatches_or_prepares_a_layer(drawing, points):
    drawing.ctrl.create_layer = MagicMock()
    assert not dims.draw_wipeout(*points, layer="Mask").ok
    drawing.ctrl.create_layer.assert_not_called()
    drawing.ctrl.run_lisp.assert_not_called()


@pytest.mark.parametrize("failure", ["empty", "wrong_type", "missing_handle", "multiple", "busy", "timeout", "changed"])
def test_wipeout_dispatch_does_not_imply_a_confirmed_result(drawing, failure):
    drawing.doc.GetVariable = lambda name: 2 if name == "CVPORT" else 0

    def run(_expression):
        if failure == "timeout":
            return {"success": False, "message": "timeout"}
        if failure != "empty":
            entity = drawing.add("AcDbLine" if failure == "wrong_type" else "AcDbWipeout")
            if failure == "missing_handle":
                entity.Handle = ""
            if failure == "multiple":
                drawing.add("AcDbWipeout")
            if failure == "busy":
                drawing.doc.GetVariable = lambda _: 1
            if failure == "changed":
                drawing.ctrl.acad.ActiveDocument = SimpleNamespace(Name="B.dwg")
        return {"success": True}

    drawing.ctrl.run_lisp.side_effect = run
    result = dims.draw_wipeout(0, 0, 10, 0, 10, 3)
    assert not result.ok and "未确认" in result and "handle" not in result.fields
    drawing.ctrl.run_lisp.assert_called_once()


def test_missing_entity_scale_does_not_inherit_an_unrelated_active_style(drawing):
    dim = drawing.add(Measurement=50, StyleName="Other")
    info = drawing.ctrl.get_dimension_properties(dim.Handle)
    assert info["success"] and "linear_scale_factor" not in info
    result = dims._dimension_readback(dim.Handle, "Distance", "Native check", 50)
    assert not result.ok and "LinearScaleFactor" in result


def test_leader_failure_removes_its_own_annotation(drawing):
    space = drawing.doc.ModelSpace
    note = SimpleNamespace(Handle="B", Delete=MagicMock())
    space.AddMText = MagicMock(return_value=note)
    space.AddLeader = MagicMock(side_effect=RuntimeError("Leader creation blocked"))
    result = text_tools.add_leader([[0, 0], [3, 5]], "note")
    assert "Leader creation blocked" in result
    note.Delete.assert_called_once()
    assert space.AddLeader.call_args.args[2] == 2


@pytest.mark.parametrize(
    ("kind", "property_name"),
    [
        ("AcDbAlignedDimension", "Normal"),
        ("AcDb2LineAngularDimension", "ExtLine1StartPoint"),
        ("AcDb2LineAngularDimension", "ExtLine2StartPoint"),
        ("AcDb3PointAngularDimension", "AngleVertex"),
        ("AcDbRadialDimensionLarge", "OverrideCenter"),
        ("AcDbRadialDimensionLarge", "JogLocation"),
    ],
)
@pytest.mark.parametrize("change", ["lost", "moved"])
def test_edit_rejects_unverified_origins_and_plane_even_when_measurement_matches(drawing, kind, property_name, change):
    dim = drawing.add(kind, Measurement=1.0, TextOverride="", **{property_name: (0.0, 0.0, 1.0)})
    dim.Update = lambda: setattr(dim, property_name, None if change == "lost" else (0.0, 1.0, 0.0))
    result = dims.set_dimension_text_override("A", "REF <>")
    assert not result.ok and "geometry changed" in result
    drawing.ctrl._record_write.assert_called_once()


def test_plan_dimension_feature_span_survives_a_fresh_scan(drawing, monkeypatch, tmp_path):
    from src.cad_database import CADDatabase
    from src.cad_tools import query_tools
    from src.cad_understanding import constraints, dimension_binding, plan

    monkeypatch.setattr(cad_controller.win32com.client, "Dispatch", lambda ent: ent)
    drawing.doc.ModelSpace.ObjectID = 1
    drawing.add("AcDbLine", OwnerID=1, Layer="OUT", Length=94, StartPoint=(154, 296, 0), EndPoint=(248, 296, 0))
    arc = drawing.add("AcDbArc", OwnerID=1, Layer="OUT", Center=(248, 302, 0), Radius=6,
                      StartAngle=1.5 * pi, EndAngle=pi / 2, Normal=(0, 0, 1))
    refs = [{"handle": "A", "snap": "start"}, {"handle": "B", "snap": "max"}]
    args = dict(x1=154, y1=302, x2=254, y2=302, text_x=200, text_y=320, feature_refs=refs)
    step = {"op": "add_linear_dimension", "args": args}
    batch = {"steps": [step]}
    assert plan.dry_run_cad_plan(batch)["handles"] == ["A", "B"]
    assert not plan.validate_cad_plan({"steps": [{"op": "delete_entity", "args": {"handle": "B"}}, step]})["ok"]
    assert not dims.add_linear_dimension(**{**args, "x2": 248}).ok and len(drawing.objects) == 2
    result = plan.execute_cad_plan(batch, allow_modify=True, transactional=False, validate_after_plan=False)
    assert result["ok"], result
    dim = drawing.objects[-1]
    dim.Layer, dim.TextOverride = "DIM", "%%c100"
    db = CADDatabase(str(tmp_path / "features.db"))

    def rescan():
        entities = drawing.ctrl.scan_model_space(detail_level="standard")["entities"]
        assert entities[-1]["planned_dimension_line_point"] == (200, 320, 0)
        assert entities[-1]["feature_refs"] == refs
        db.upsert_entities_batch([query_tools._scan_entity_record(e) for e in entities])
        return constraints.extract_dimension_constraints(db)["data"]["constraints"][0]

    item = rescan()
    assert item["target_handles"] == ["A", "B", "C"] and item["constraint_type"] == "distance"
    assert item["status"] == "satisfied" and item["actual"] == item["value"] == 100
    assert dimension_binding.bind_dimension_to_geometry("C", db)["handles"] == ["A", "B", "C"]
    arc.StartAngle, arc.EndAngle = arc.EndAngle, arc.StartAngle
    assert rescan()["status"] == "unknown"


def test_plan_dimension_conditions_validate_and_read_live_properties(drawing, monkeypatch):
    from src.cad_tools import query_tools
    from src.cad_understanding.plan import dry_run_cad_plan
    from src.cad_understanding.plan_verification import capture_preserved, check_condition

    monkeypatch.setattr(query_tools, "ctrl", drawing.ctrl)
    dim = drawing.add("AcDbDiametricDimension", Measurement=40, TextOverride="", TextPosition=(5, 6, 0))
    base = {"type": "measurement", "target": "A", "value": 40}
    override = {"type": "text_override", "target": "A", "value": "REF <>"}
    point = {"type": "text_position", "target": "A", "value": [5, 6]}
    example = {
        "preconditions": [base, {**override, "value": ""}],
        "preserve": [{"target": "A", "properties": ["measurement", "text_position"]}],
        "steps": [{"op": "set_dimension_text_override", "args": {"handle": "A", "text": "REF <>"}}],
        "postconditions": [base, override, point],
    }
    assert dry_run_cad_plan(example)["ok"]
    assert all(check_condition(c)["ok"] for c in example["preconditions"])
    preserved = capture_preserved(example["preserve"])
    assert not check_condition(override)["ok"]
    dim.TextOverride = "ref <>"
    assert not check_condition(override)["ok"]
    dim.TextOverride = "REF <>"
    assert all(check_condition(c)["ok"] for c in example["postconditions"] + preserved)
    dim.TextPosition = (5, 6, 1)
    assert not check_condition(point)["ok"]
    dim.Measurement = 39
    assert not check_condition(base)["ok"]
    dim.ObjectName = "AcDbText"
    assert "not a native dimension" in check_condition(override)["reason"]


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("measurement", True),
        ("measurement", "Ø40"),
        ("measurement", float("inf")),
        ("text_override", 3),
        ("text_override", None),
        ("text_override", "a\x00b"),
        ("text_override", "a" * 257),
        ("text_position", [1]),
        ("text_position", [0, float("nan"), 0]),
    ],
)
def test_plan_rejects_invalid_dimension_checks(kind, value):
    from src.cad_understanding.plan import validate_cad_plan

    plan = {
        "steps": [{"op": "set_dimension_text_override", "args": {"handle": "A", "text": ""}}],
        "preconditions": [{"target": "A", "type": kind, "value": value}],
    }
    result = validate_cad_plan(plan)
    assert not result["ok"] and result["data"]["errors"][0]["path"] == "preconditions[0]"
