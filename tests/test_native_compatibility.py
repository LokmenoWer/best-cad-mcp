"""Contract tests for native readback, dispatch and non-destructive failure paths."""

import math
from types import SimpleNamespace as Obj
from unittest.mock import MagicMock, Mock

import pytest

from src import hatch_gradient
from src import cad_controller
from src.cad_controller import CADController
from src.cad_tools import drawing_tools
from src.cad_utils import apply_entity_color, checked_color_index
from src.operation_result import failure_message
from src.polyline_geometry import point_at_parameter, vertices


@pytest.fixture()
def cad(monkeypatch):
    ctrl = object.__new__(CADController)
    ctrl._initialized = False
    ctrl.__init__()
    doc = MagicMock()
    doc.Name = "Owned.dwg"
    doc.FullName = ""
    ctrl.doc = doc
    ctrl.acad = Obj(
        ActiveDocument=doc, Documents=Obj(Count=1, Item=lambda i: doc), GetAcadState=lambda: Obj(IsQuiescent=True)
    )
    ctrl._ensure_connected = Mock()
    ctrl._wait_quiescent = Mock(return_value=True)
    ctrl._get_entity = Mock()
    ctrl._prepare_application_for_file_operation = Mock()
    ctrl._default_template_candidates = Mock(return_value=[])
    ctrl._set_file_dialog_vars = Mock(return_value={})
    ctrl._restore_vars = Mock(return_value=[])
    monkeypatch.setattr(drawing_tools, "ctrl", ctrl)
    monkeypatch.setattr(drawing_tools, "db", MagicMock())
    return ctrl


def test_uncertain_add_never_retries_or_claims_another_open_drawing(cad):
    docs = cad.acad.Documents
    existing = cad.doc
    created = Obj(Name="Other.dwg", FullName="")

    def dispatched(*args):
        docs.Count = 2
        docs.Item = [existing, created].__getitem__
        # The previous file is still active.
        raise RuntimeError("Lost response")

    docs.Add = Mock(side_effect=dispatched)
    result = cad.create_drawing()
    assert not result["success"]
    docs.Add.assert_called_once_with()
    existing.SendCommand.assert_not_called()


@pytest.mark.parametrize("failure", ["missing_name", "wrong_proxy", "stale_document", "unexpected_path", "settings"])
def test_rename_or_identity_failure_does_not_replay_add(cad, failure):
    docs = cad.acad.Documents
    existing = cad.doc
    created = Obj(Name="Drawing2.dwg", FullName="", ModelSpace=Obj(Count=0))
    other = Obj(Name="Drawing2.dwg", FullName="")
    if failure == "missing_name":
        created.Name = ""
    if failure == "unexpected_path":
        created.FullName = "C:/UserDrawing.dwg"
    if failure == "settings":
        cad._restore_vars.return_value = ["FILEDIA"]

    def dispatched():
        docs.Count = 2
        docs.Item = [existing, created].__getitem__
        if failure != "stale_document":
            cad.acad.ActiveDocument = created
        return other if failure == "wrong_proxy" else created

    docs.Add = Mock(side_effect=dispatched)
    result = cad.create_drawing()
    assert not result["success"]
    if failure == "settings":
        assert "FILEDIA" in result["message"]
    docs.Add.assert_called_once_with()
    existing.SendCommand.assert_not_called()


@pytest.mark.parametrize("mode", ["activate", "save", "write"])
def test_import_dxf_rechecks_empty_unsaved_document_immediately_before_dispatch(cad, tmp_path, mode):
    path = tmp_path / "input.dxf"
    path.write_text("stub")
    doc = cad.doc
    doc.ModelSpace.Count = 0
    cad.create_drawing = Mock(return_value={"success": True, "name": doc.Name})

    def change():
        if mode == "activate":
            cad.acad.ActiveDocument = Obj(Name=doc.Name, FullName="")
        if mode == "save":
            doc.FullName = "other.dwg"
        if mode == "write":
            doc.ModelSpace.Count = 1

    cad._prepare_application_for_file_operation = change
    assert not cad.import_dxf(str(path), True)["success"]
    doc.Import.assert_not_called()


@pytest.mark.parametrize(("bulge", "y"), [(1, -5), (-1, 5), (0.5, -2.5), (-2, 10), (1e-10, -5e-10), (0, 0)])
def test_fractional_parameter_uses_arc_length_not_chord_or_nearest_vertex(bulge, y):
    p = Obj(
        ObjectName="AcDbPolyline",
        Coordinates=[0, 0, 10, 0, 10, 12],
        Closed=True,
        GetBulge=lambda i: bulge if i == 0 else 0,
    )
    assert point_at_parameter(p, 0.5) == pytest.approx((5, y), abs=1e-11)
    assert point_at_parameter(p, 2.25) == pytest.approx((7.5, 9))
    assert point_at_parameter(p, 3) == (0, 0)
    with pytest.raises(ValueError):
        point_at_parameter(p, 3.01)


def test_legacy_planar_ocs_differs_from_three_dimensional_vertex_layout(cad):
    pline = Obj(
        ObjectName="AcDb2dPolyline",
        Coordinates=(1, 0, 88, 3, 4, 88),
        Type=0,
        Closed=False,
        Normal=(0, 1, 0),
        Elevation=12,
        GetBulge=lambda i: 0,
    )
    cad._get_entity.return_value = pline
    assert vertices(pline) == [(1, 0), (3, 4)]
    result = cad.polyline_get_point_at_param("1", 0.5)
    assert result["point"] == pytest.approx([-2, 12, 2])
    pline.Type = 1
    with pytest.raises(ValueError):
        vertices(pline)
    pline.ObjectName = "AcDb3dPolyline"
    pline.Type = 0
    assert point_at_parameter(pline, 0.5) == (2, 2, 88)
    with pytest.raises(ValueError):
        point_at_parameter(pline, math.nan)


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("polyline_get_width", (0,)),
        ("polyline_set_width", (0, 1, 2)),
        ("polyline_constant_width", (1,)),
        ("polyline_get_bulge", (0,)),
        ("polyline_set_bulge", (0, 0.5)),
        ("polyline_add_vertex", (0, 1, 2)),
    ],
)
def test_3d_polyline_has_no_planar_width_bulge_or_insert(cad, method, args):
    pline = MagicMock()
    pline.ObjectName = "AcDb3dPolyline"
    cad._get_entity.return_value = pline
    assert not getattr(cad, method)("B", *args)["success"]
    assert not pline.mock_calls and "ConstantWidth" not in vars(pline)


@pytest.mark.parametrize("color", [-1, 257, 0.5, "purple-ish", True, None, "-1"])
def test_drawing_color_rejects_unknown_names_without_writing(cad, color):
    with pytest.raises(ValueError):
        checked_color_index(color)
    cad.add_circle = Mock()
    assert failure_message(drawing_tools.draw_circle(0, 0, 5, color=color))
    cad.add_circle.assert_not_called()


def test_requested_bylayer_overrides_current_fixed_color_and_rejects_ignored_writes():
    entity = Obj(Color=3)
    apply_entity_color(entity, "bylayer")
    assert entity.Color == 256

    class Ignored:
        Color = property(lambda self: 2, lambda self, v: None)

    with pytest.raises(RuntimeError, match="did not retain"):
        apply_entity_color(Ignored(), "red")


def test_true_color_validates_input_and_round_trips_native_channels(cad):
    class Ignored:
        TrueColor = property(lambda self: Obj(Red=0, Green=0, Blue=0), lambda self, value: None)

    cad._get_entity.return_value = Ignored()
    cad._create_ac_cm_color = Mock(return_value=RGB())
    assert not cad.set_entity_truecolor("1", 256, 0, 0)["success"]
    cad._create_ac_cm_color.assert_not_called()
    result = cad.set_entity_truecolor("1", 13, 15, 12)
    assert not result["success"] and "readback" in result["message"]


class RGB:
    def SetRGB(self, r, g, b):
        self.Red, self.Green, self.Blue = r, g, b


def test_failed_gradient_change_restores_hatch_parameters():
    h = MagicMock(
        HatchObjectType=0, PatternType=1, PatternName="ANSI31", PatternScale=1.5, PatternAngle=0.5, PatternDouble=False
    )
    h.Evaluate.side_effect = [ValueError("bad gradient"), None]
    with pytest.raises(ValueError, match="bad gradient"):
        hatch_gradient.set_gradient(h, 1, "cyan", "blue", RGB, Mock())
    assert h.HatchObjectType == 0
    h.SetPattern.assert_called_once_with(1, "ANSI31")
    assert h.PatternScale == 1.5 and h.PatternAngle == 0.5 and h.Evaluate.call_count == 2


def test_gradient_rejects_invalid_index_and_colors_before_touching_native_pattern():
    h = MagicMock()
    for idx, first in [(9, "red"), (-1, "red"), (2, "orange-blue"), (True, "red"), (1.5, "red")]:
        with pytest.raises(ValueError):
            hatch_gradient.set_gradient(h, idx, first, "green", RGB, Mock())
    assert not h.mock_calls and "HatchObjectType" not in vars(h)


def test_gradient_color_failure_happens_before_hatch_write():
    h = MagicMock()

    def make_color():
        return Obj(SetRGB=Mock(), Red=0, Green=0, Blue=0)

    with pytest.raises(RuntimeError, match="SetRGB"):
        hatch_gradient.set_gradient(h, 0, "red", "cyan", make_color, Mock())
    assert not h.mock_calls and "HatchObjectType" not in vars(h)


def test_gradient_replacement_restores_the_original_native_colors_and_angle():
    first, second = RGB(), RGB()
    first.SetRGB(17, 30, 47)
    second.SetRGB(49, 202, 2)
    h = Obj(HatchObjectType=1, GradientName="LINEAR", GradientColor1=first, GradientColor2=second,
            GradientAngle=0.75, GradientCentered=True)
    expected = hatch_gradient.describe(h)
    h.Evaluate = Mock(side_effect=[RuntimeError("first evaluation failed"), None])
    with pytest.raises(RuntimeError, match="first evaluation failed") as caught:
        hatch_gradient.set_gradient(h, 3, "blue", "red", RGB, Mock())
    assert "unconfirmed" not in str(caught.value)
    assert h.GradientColor1 is first and h.GradientColor2 is second
    assert hatch_gradient.describe(h) == expected
    h.Evaluate = Mock()
    result = hatch_gradient.set_gradient(h, 3, "blue", "red", RGB, Mock())
    assert result["gradient_name"] == "SPHERICAL"
    assert result["gradient_color1"] == (0, 0, 255) and result["gradient_color2"] == (255, 0, 0)


@pytest.mark.parametrize("pattern", ["USER", "ANSI31", "SOLID"])
@pytest.mark.parametrize("ignore_restore", [True, False])
def test_failed_gradient_conversion_checks_restored_pattern_and_spacing(pattern, ignore_restore):
    kind = 0 if pattern == "USER" else 1
    hatch = Obj(HatchObjectType=0, PatternType=kind, PatternName=pattern)
    if kind == 0:
        hatch.PatternSpace, hatch.PatternAngle, hatch.PatternDouble = 3.5, 0.75, True
    elif pattern != "SOLID":
        hatch.PatternScale, hatch.PatternAngle = 1.5, 0.75

    def reset(k, name):
        assert k == kind and name == pattern
        if not ignore_restore:
            hatch.PatternName = name

    def evaluate():
        if hatch.HatchObjectType == 1:
            hatch.PatternName = "gradient"
            if kind == 0:
                hatch.PatternSpace, hatch.PatternDouble = 1.0, False
            raise ValueError("bad switch")

    hatch.SetPattern, hatch.Evaluate = reset, evaluate
    with pytest.raises(RuntimeError if ignore_restore else ValueError, match="bad switch") as caught:
        hatch_gradient.set_gradient(hatch, 0, "red", "green", RGB, Mock())
    assert ("restoration unconfirmed" in str(caught.value)) is ignore_restore
    if pattern == "USER":
        assert hatch.PatternSpace == 3.5 and hatch.PatternDouble and not hasattr(hatch, "PatternScale")
    elif pattern == "SOLID":
        assert not hasattr(hatch, "PatternScale") and not hasattr(hatch, "PatternAngle")


def test_trace_and_solid_pass_four_wcs_points(cad, monkeypatch):
    monkeypatch.setattr(cad_controller, "to_variant_point", lambda *args: args)
    monkeypatch.setattr(cad_controller, "to_variant_array", tuple)
    model = cad.doc.ModelSpace
    model.AddSolid.return_value = Obj(Handle="A", Color=256, Layer="0")
    model.AddTrace.return_value = Obj(Handle="B", Color=256, Layer="0")
    points = [0, 0, 0, 9, 12, 0, 12, 9]
    drawing_tools.draw_trace(points)
    model.AddTrace.assert_called_once_with((0, 0, 0, 0, 9, 0, 12, 0, 0, 12, 9, 0))
    args = dict(p1_x=0, p1_y=0, p2_x=0, p2_y=9, p3_x=12, p3_y=0, p4_x=12)
    assert failure_message(drawing_tools.draw_2d_solid(**args))
    model.AddSolid.assert_not_called()
    drawing_tools.draw_2d_solid(**args, p4_y=9)
    model.AddSolid.assert_called_once_with((0, 0, 0), (0, 9, 0), (12, 0, 0), (12, 9, 0))


@pytest.mark.parametrize("unit", range(4))
def test_distance_conversion_public_enum_maps_to_activex(cad, unit):
    cad.real_to_string(3.5, unit, 4)
    cad.distance_to_real("3.5", unit)
    cad.doc.Utility.RealToString.assert_called_once_with(3.5, unit + 2, 4)
    cad.doc.Utility.DistanceToReal.assert_called_once_with("3.5", unit + 2)


def test_table_cells_are_paged_without_probing_other_cells(cad):
    table = Obj(ObjectName="AcDbTable", Handle="A", Rows=100, Columns=10, GetText=Mock(return_value="ok"))
    cad._get_entity.return_value = table
    page = cad.get_entity_properties("A", table_cell_offset=18, table_cell_limit=3)
    assert [c["row"] for c in page["cells"]] == [1, 1, 2]
    assert [c["col"] for c in page["cells"]] == [8, 9, 0]
    assert page["next_cell_offset"] == 21
    assert not cad.get_entity_properties("A", table_cell_limit=257)["success"]
    assert table.GetText.call_count == 3
    assert not cad._set_auto_row_height(table, False)
    assert not hasattr(table, "AutoRowHeight")


def test_bad_group_target_never_leaves_an_empty_native_group(cad):
    cad._get_entity.side_effect = [Obj(Handle="1"), None]
    assert not cad.create_group("G", ["1", "2"])["success"]
    cad.doc.Groups.Add.assert_not_called()


def test_invalid_undo_redo_count_does_not_send_a_command(cad):
    for method in [cad.undo, cad.redo]:
        for count in [0, -1, False]:
            assert not method(count)["success"]
    cad.doc.SendCommand.assert_not_called()
