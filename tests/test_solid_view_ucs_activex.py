"""Exercise AutoCAD 2020 ActiveX contracts without opening an AutoCAD session."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src import cad_controller
from src.cad_controller import CADController
from src.cad_tools import advanced_tools, solid_tools, view_tools
from src.document_scope import document_scope
from src.operation_result import failure_message, output_handles, source_handles


@pytest.fixture
def cad(monkeypatch):
    ctrl = object.__new__(CADController)
    ctrl._initialized = False
    ctrl.__init__()
    doc = SimpleNamespace(
        entities={}, variables={"WORLDUCS": 1, "VIEWTWIST": 0.0}, Application=Mock(), ModelSpace=Mock(), ActiveSpace=1,
    )
    doc.GetVariable = doc.variables.__getitem__
    doc.HandleToObject = doc.entities.__getitem__
    ctrl.doc = doc
    ctrl.acad = SimpleNamespace(Documents=SimpleNamespace(Count=1), ActiveDocument=doc)
    ctrl._ensure_connected = lambda: None
    ctrl._wait_quiescent = lambda **kwargs: True
    monkeypatch.setattr(cad_controller.win32com.client, "VARIANT", lambda kind, value: value)
    for module in (advanced_tools, solid_tools, view_tools):
        monkeypatch.setattr(module, "ctrl", ctrl)
    monkeypatch.setattr(solid_tools, "db", Mock())
    return ctrl


def solid(handle, **extra):
    return SimpleNamespace(Handle=handle, ObjectName="AcDb3dSolid", Layer="0", Color=256, **extra)


@pytest.mark.parametrize(
    ("raw", "create", "interferes", "handle"),
    [
        ((None, False), True, False, None),
        ((False, None), False, False, None),
        ((None, True), False, True, None),
        ((solid("C"), True), True, True, "C"),
        ((0, True, solid("C")), True, True, "C"),
        ((True, solid("C")), True, True, "C"),
        (solid("C"), True, True, "C"),
    ],
)
def test_interference_separates_flag_from_optional_output(cad, raw, create, interferes, handle):
    check = Mock(return_value=raw)
    cad.doc.entities.update(A=solid("A", CheckInterference=check), B=solid("B"))
    with document_scope(invalidate=Mock()) as scope:
        result = json.loads(solid_tools.check_interference("A", "B", create))
        assert result["success"], result
        assert result["interferes"] is interferes
        assert result.get("interference_solid_handle") == handle
        assert scope.dirty == bool(handle)
    check.assert_called_once_with(cad.doc.entities["B"], create)


def test_explicit_interference_out_parameter(cad, monkeypatch):
    monkeypatch.setattr(cad_controller.pythoncom, "VT_BYREF", 0x4000, raising=False)
    monkeypatch.setattr(cad_controller.pythoncom, "VT_BOOL", 11, raising=False)
    monkeypatch.setattr(
        cad_controller.win32com.client, "VARIANT", lambda kind, value: SimpleNamespace(kind=kind, value=value)
    )

    def check(other, create, flag):
        assert other.Handle == "B" and create is False and flag.kind == 0x400B
        flag.value = True

    cad.doc.entities.update(A=solid("A", CheckInterference=check), B=solid("B"))
    assert cad.solid_check_interference("A", "B", False) == {"success": True, "interferes": True}


@pytest.mark.parametrize("raw", [None, (None, True), (solid("C"), False), (SimpleNamespace(), True)])
def test_unconfirmed_interference_never_replays_creation(cad, raw):
    check = Mock(return_value=raw)
    cad.doc.entities.update(A=solid("A", CheckInterference=check), B=solid("B"))
    assert failure_message(solid_tools.check_interference("A", "B", True))
    check.assert_called_once()


def test_scalar_region_and_vector_solid_inertia_and_radii(cad):
    cad.doc.entities.update(
        A=solid("A", Volume=1000, ProductOfInertia=(1, 2, 3), RadiiOfGyration=(4, 5, 6), SolidType="Box"),
        B=SimpleNamespace(ObjectName="AcDbRegion", Area=100, Perimeter=40, ProductOfInertia=12.5),
    )
    box, region = cad.get_entity_properties("A"), cad.get_entity_properties("B")
    assert box["radius_of_gyration"] == box["radii_of_gyration"] == [4, 5, 6]
    assert box["product_of_inertia"] == [1, 2, 3] and box["solid_type"] == "Box"
    assert region["product_of_inertia"] == 12.5
    assert not cad.solid_check_interference("A", "B")["success"]


def test_boolean_with_disjoint_inputs_and_missing_region_sources(cad):
    box = solid("A", Volume=1000, Boolean=Mock())
    cad.doc.entities.update(A=box, B=solid("B", Volume=500))
    assert failure_message(solid_tools.solid_boolean("A", "B", "intersect"))
    assert failure_message(solid_tools.solid_boolean("A", "a", "subtract"))
    box.Boolean.assert_called_once()
    assert failure_message(solid_tools.add_region(["A", "missing"]))
    cad.doc.ModelSpace.AddRegion.assert_not_called()
    cad.doc.ModelSpace.AddRegion.return_value = ()
    assert failure_message(solid_tools.add_region(["A"]))


def test_slice_keeps_both_parts_by_default_and_reverses_for_negative_only(cad):
    box = solid("A", Volume=1000, SectionSolid=Mock(return_value=None))
    cad.doc.entities["A"] = box
    a, b, c = [0, 0, 0], [0, 1, 0], [0, 0, 1]

    def cut(p, q, r, negative):
        box.Volume /= 2
        return solid("C") if negative else None

    box.SliceSolid = Mock(side_effect=cut)
    assert cad.solid_slice("A", a, b, c)["result_handle"] == "C"
    box.SliceSolid.assert_called_with(a, b, c, True)
    assert cad.solid_slice("A", a, b, c, True)["result_handle"] == "A"
    box.SliceSolid.assert_called_with(a, c, b, False)
    assert not cad.solid_section("A", a, b, c)["success"]
    box.SectionSolid.return_value = SimpleNamespace(Handle="D")
    assert cad.solid_section("A", a, b, c)["region_handle"] == "D"


@pytest.mark.parametrize(
    ("tool", "method", "sizes"),
    [
        ("draw_box", "AddBox", (10, 5, 2)),
        ("draw_cylinder", "AddCylinder", (2, 8)),
        ("draw_cone", "AddCone", (3, 9)),
        ("draw_sphere", "AddSphere", (4,)),
        ("draw_torus", "AddTorus", (8, 1)),
        ("draw_wedge", "AddWedge", (5, 4, 3)),
        ("draw_elliptical_cone", "AddEllipticalCone", (3, 2, 8)),
        ("draw_elliptical_cylinder", "AddEllipticalCylinder", (4, 1, 9)),
    ],
)
def test_primitive_parameters_and_color_readback(cad, tool, method, sizes):
    create = getattr(cad.doc.ModelSpace, method)
    create.return_value = solid("A")
    result = getattr(solid_tools, tool)(1, 2, 3, *sizes, color="red")
    assert not failure_message(result), result
    create.assert_called_once_with([1, 2, 3], *sizes)
    assert solid_tools.db.upsert_entity.call_args.kwargs["color"] == 1


@pytest.mark.parametrize(
    ("tool", "method", "args"),
    [
        ("draw_box", "AddBox", (1, 2, 3, 4, 5, 6)),
        ("draw_3d_mesh", "Add3DMesh", (2, 2, [0, 0, 0, 1, 0, 0, 0, 1, 0, 1, 1, 0])),
        ("draw_polyface_mesh", "AddPolyfaceMesh", ([0, 0, 0, 1, 0, 0, 1, 1, 0, 0, 1, 0], [1, 2, 3, 4])),
        ("draw_3d_face", "Add3DFace", (0, 0, 0, 1, 0, 0, 0, 1, 0)),
    ],
)
def test_invalid_color_never_creates_and_lost_color_never_replays(cad, tool, method, args):
    class LostColor:
        Handle = "A3"
        Layer = "0"

        @property
        def Color(self):
            return 256

        @Color.setter
        def Color(self, value):
            pass

    create = getattr(cad.doc.ModelSpace, method)
    create.return_value = LostColor()
    draw = getattr(solid_tools, tool)
    assert failure_message(draw(*args, color="no-such-color"))
    create.assert_not_called()
    result = draw(*args, color="red")
    assert failure_message(result) and "A3" in result
    create.assert_called_once()
    solid_tools.db.upsert_entity.assert_not_called()


@pytest.mark.parametrize(
    "partial", [(0, None, None), (None, 2, None), (None, None, 0), (0, 2, None), (None, 2, 0), (0, None, 0)]
)
def test_3d_face_requires_all_three_coordinates_for_a_fourth_vertex(cad, partial):
    cad.create_layer = Mock()
    result = solid_tools.draw_3d_face(0, 0, 0, 2, 0, 0, 2, 2, 0, *partial, layer="unused")
    assert failure_message(result) and "z4" in result
    cad.create_layer.assert_not_called()
    cad.doc.ModelSpace.Add3DFace.assert_not_called()


@pytest.mark.parametrize("fourth", [(), (0, 2, 0)])
def test_3d_face_triangle_and_planar_fourth_vertex_are_distinct(cad, fourth):
    create = cad.doc.ModelSpace.Add3DFace
    create.return_value = SimpleNamespace(Handle="5C", Color=256)
    result = solid_tools.draw_3d_face(0, 0, 0, 2, 0, 0, 2, 2, 0, *fourth)
    assert not failure_message(result)
    create.assert_called_once_with([0, 0, 0], [2, 0, 0], [2, 2, 0], list(fourth) if fourth else [2, 2, 0])


@pytest.mark.parametrize("returned", [None, SimpleNamespace(Handle=""), SimpleNamespace(Handle="a1")])
def test_mirror_3d_requires_a_distinct_confirmed_copy(cad, returned):
    mirror = Mock(return_value=returned)
    cad.doc.entities["A1"] = solid("A1", Mirror3D=mirror)
    stale = Mock()
    with document_scope(invalidate=stale):
        result = solid_tools.mirror_3d("A1", 0, 0, 0, 1, 0, 0, 0, 0, 1)
    assert failure_message(result) and not output_handles(result), result
    mirror.assert_called_once()
    stale.assert_called_once()


def test_mirror_3d_preserves_source_and_uses_three_distinct_wcs_points(cad):
    mirror = Mock(return_value=solid("A2"))
    cad.doc.entities["A1"] = solid("A1", Mirror3D=mirror)
    assert failure_message(solid_tools.mirror_3d("A1", 1, 2, 3, 2, 3, 4, 3, 4, 5))
    mirror.assert_not_called()
    result = solid_tools.mirror_3d("A1", 1, 2, 3, 2, 2, 3, 1, 2, 4)
    mirror.assert_called_once_with([1, 2, 3], [2, 2, 3], [1, 2, 4])
    assert source_handles(result) == ["A1"] and output_handles(result) == ["A2"]


def test_unsaved_ucs_is_read_without_creating_an_object(cad):
    cad.doc.variables.update(UCSNAME="", UCSORG=(1, 2, 3), UCSXDIR=(0, 1, 0), UCSYDIR=(-1, 0, 0))
    cad.doc.UserCoordinateSystems = Mock()
    active = json.loads(advanced_tools.get_active_ucs())
    assert active["name"] == "" and active["origin"] == [1, 2, 3]
    assert active["x_vector"] == [0, 1, 0] and active["y_vector"] == [-1, 0, 0]
    cad.doc.UserCoordinateSystems.Add.assert_not_called()


def test_named_ucs_activation_and_list_failures(cad):
    frame = SimpleNamespace(Name="U1", Origin=(10, 20, 0), XVector=(1, 0, 0), YVector=(0, 1, 0))
    frames = cad.doc.UserCoordinateSystems = Mock(Count=1)
    frames.Add.return_value = frames.Item.return_value = frame
    assert not failure_message(advanced_tools.create_ucs(10, 20, 0, 11, 20, 0, 10, 21, 0, "U1"))
    frames.Add.assert_called_once_with([10, 20, 0], [11, 20, 0], [10, 21, 0], "U1")
    assert not failure_message(advanced_tools.set_active_ucs("U1"))
    assert cad.get_active_ucs()["name"] == "U1"
    assert "U1" in advanced_tools.get_all_ucs()
    cad.doc.variables["UCSNAME"] = ""
    assert failure_message(advanced_tools.set_active_ucs("U1"))
    frames.Item.side_effect = RuntimeError("read failed")
    assert failure_message(advanced_tools.get_all_ucs())


def test_save_and_restore_use_native_viewport_and_detect_dropped_writes(cad):
    current = cad.doc.ActiveViewport = SimpleNamespace(
        Center=(11, -7), Direction=(0, 0, 1), Target=(0, 0, 0), Width=80, Height=50
    )
    views = cad.doc.Views = Mock(Count=1)
    item = SimpleNamespace(Handle="AA", Name="zoom", ObjectName="AcDbViewTableRecord")
    views.Add.return_value = views.Item.return_value = item
    cad.doc.entities["AA"] = item
    assert not failure_message(advanced_tools.save_named_view("zoom"))
    assert item.Center == [11, -7] and item.Target == [0, 0, 0]
    assert cad.get_entity_properties("AA")["width"] == 80
    assert json.loads(advanced_tools.get_named_views())[0]["center"] == [11, -7]
    current.Center = (20, 30)
    current.SetView = Mock()
    assert failure_message(advanced_tools.restore_named_view("zoom"))
    current.SetView.side_effect = lambda view: setattr(current, "Center", view.Center)
    assert not failure_message(advanced_tools.restore_named_view("zoom"))
    current.SetView.assert_called_with(item)
    views.Item.side_effect = RuntimeError("read failed")
    assert failure_message(advanced_tools.get_named_views())


def test_named_view_uses_visible_client_when_template_viewport_is_stale(cad):
    # AutoCAD 2020 may return the template settings from ActiveViewport even
    # after ZoomCenter/ZoomScaled. Its record is not the visible window.
    stale = cad.doc.ActiveViewport = SimpleNamespace(
        Center=(310.21, 148.5), Width=620.42, Height=297, Target=(0, 0, 0), Direction=(0, 0, 1)
    )
    live = cad.doc.variables
    live.update(VIEWCTR=(14, 9, 0), VIEWSIZE=20, SCREENSIZE=(1600, 900), TARGET=(0, 0, 0), VIEWDIR=(0, 0, 1))
    views = cad.doc.Views = Mock(Count=1)
    saved = views.Add.return_value = views.Item.return_value = SimpleNamespace(Name="Reference", Handle="85")
    assert cad.save_named_view("Reference")["success"]
    assert saved.Center == [14, 9] and saved.Height == 20
    assert saved.Width == pytest.approx(20 * 1600 / 900)
    live.update(VIEWCTR=(24, 4, 0))
    stale.SetView = Mock(side_effect=lambda _: live.update(VIEWCTR=(310.21, 168.13), VIEWSIZE=336.26))
    cad.doc.Application.ZoomCenter.side_effect = lambda point, h: live.update(VIEWCTR=point, VIEWSIZE=h)
    result = cad.restore_named_view("Reference")
    assert result["success"], result
    cad.doc.Application.ZoomCenter.assert_called_once_with([14, 9, 0], 20)
    assert stale.Center == (310.21, 148.5)
    assert cad.get_current_view()["center"] == [14, 9, 0]


def test_view_uses_real_coordinates_and_relative_zoom(cad):
    assert failure_message(view_tools.get_current_view())
    assert failure_message(view_tools.pan(1, 2))
    cad.doc.variables.update(VIEWCTR=(10, 20), VIEWSIZE=50, SCREENSIZE=(800, 500), WORLDUCS=0)
    cad.doc.Utility = Mock()
    cad.doc.Utility.TranslateCoordinates.return_value = (95, 210, 0)
    assert not failure_message(view_tools.pan(1, -2))
    cad.doc.Utility.TranslateCoordinates.assert_called_once_with([11, 18, 0], 1, 0, False)
    cad.doc.Application.ZoomCenter.assert_called_once_with([95, 210, 0], 50)
    assert json.loads(view_tools.get_current_view())["width"] == 80
    assert failure_message(view_tools.zoom_scale(0))
    assert not failure_message(view_tools.zoom_scale(2))
    cad.doc.Application.ZoomScaled.assert_called_once_with(2, 1)


def test_rotated_ucs_uses_wcs_points_but_does_not_translate_a_direction(cad, monkeypatch):
    from src.cad_tools import file_tools
    from src.cad_understanding.view_grounding import get_current_view_context

    cad.doc.variables.update(
        WORLDUCS=0, VIEWCTR=(46, -78, 0), VIEWSIZE=90, SCREENSIZE=(1600, 900),
        TARGET=(-20, 10, 0), VIEWDIR=(0, 0, 1),
    )

    def translate(point, source, target, vector):
        assert (source, target) == (1, 0)
        x, y, z = point
        return (-y, x, z) if vector else (10 - y, 20 + x, z)

    cad.doc.Utility = SimpleNamespace(TranslateCoordinates=translate)
    result = cad.get_current_view()
    assert result["center"] == [46, -78, 0] and result["target"] == [-20, 10, 0]
    assert result["wcs"] == {"center": [88, 66, 0], "target": [0, 0, 0], "direction": [0, 0, 1]}
    camera = cad._visible_view_properties()
    assert camera["target"] == [0, 0, 0] and camera["center"] == [88, 66]
    monkeypatch.setattr(file_tools, "get_document_info", lambda: "{}")
    context = get_current_view_context(image_size=(1600, 900))
    assert context["view"]["center"] == [88, 66, 0]
    assert context["view"]["target"] == [0, 0, 0]


def test_missing_view_variables_use_native_viewport_spaces_once(cad):
    cad.doc.variables.update(WORLDUCS=0, VIEWSIZE=50, SCREENSIZE=(1600, 900))
    cad.doc.ActiveViewport = SimpleNamespace(Center=(14, 9), Target=(0, 0, 0), Direction=(0, 0, 1))
    steps = []

    def translate(point, source, target, vector):
        steps.append((point, source, target, vector))
        return {(2, 0): [14, 9, 0], (2, 1): [-11, -4, 0], (1, 0): [21, 22, 0]}[source, target]

    cad.doc.Utility = SimpleNamespace(TranslateCoordinates=translate)
    assert cad.get_current_view()["wcs"]["target"] == [0, 0, 0]
    assert cad.pan(13, -7)["success"]
    assert steps == [
        ([14, 9, 0], 2, 0, False),
        ([14, 9, 0], 2, 1, False),
        ([2, -11, 0], 1, 0, False),
    ]
    cad.doc.Application.ZoomCenter.assert_called_with([21, 22, 0], 50)


def test_invalid_ucs_conversion_does_not_create_a_view(cad):
    cad.doc.variables.update(
        WORLDUCS=0, VIEWCTR=(46, -78, 0), VIEWSIZE=90, SCREENSIZE=(1600, 900),
        TARGET=(-20, 10, 0), VIEWDIR=(0, 0, 1),
    )
    cad.doc.Utility = SimpleNamespace(TranslateCoordinates=Mock(return_value=(0, float("nan"), 1)))
    cad.doc.Views = Mock()
    assert not cad.save_named_view("invalid")["success"]
    cad.doc.Views.Add.assert_not_called()
    assert not cad.pan(1, -2)["success"]
    cad.doc.Application.ZoomCenter.assert_not_called()


@pytest.mark.parametrize("busy", [True, False])
def test_unconfirmed_world_ucs_never_relabels_local_coordinates_as_wcs(cad, monkeypatch, busy):
    cad.doc.variables.update(
        WORLDUCS=0, VIEWCTR=(46, -78, 0), VIEWSIZE=90, SCREENSIZE=(1600, 900),
        TARGET=(-20, 10, 0), VIEWDIR=(0, 0, 1),
    )
    monkeypatch.setattr(cad_controller.time, "sleep", Mock())
    attempts = []

    def get(name):
        if name == "WORLDUCS":
            attempts.append(name)
            if not busy:
                raise ValueError("Unreadable coordinate system.")
            if len(attempts) == 1:
                raise RuntimeError(-2147418111, "RPC_E_CALL_REJECTED")
        return cad.doc.variables[name]

    def translate(point, source, target, vector):
        assert (source, target) == (1, 0)
        x, y, z = point
        return (-y, x, z) if vector else (10 - y, 20 + x, z)

    cad.doc.GetVariable = get
    cad.doc.Utility = SimpleNamespace(TranslateCoordinates=translate)
    views = cad.doc.Views = Mock()
    saved = views.Add.return_value = views.Item.return_value = SimpleNamespace(Name="Local", Handle="A1")
    assert cad.save_named_view("Local")["success"]
    assert len(attempts) == (2 if busy else 1)
    assert saved.Center == [88, 66] and saved.Target == [0, 0, 0] and saved.Direction == [0, 0, 1]
    views.Add.assert_called_once()
    assert cad.pan(13, -7)["success"]
    cad.doc.Application.ZoomCenter.assert_called_once_with([95, 79, 0], 90)


@pytest.mark.parametrize("name", ["VIEWTWIST", "WORLDUCS"])
def test_unresolved_camera_stops_before_creating_a_view(cad, name):
    cad.doc.variables.update(
        VIEWCTR=(46, -78, 0), VIEWSIZE=90, SCREENSIZE=(1600, 900), TARGET=(-20, 10, 0), VIEWDIR=(0, 0, 1),
    )
    del cad.doc.variables[name]
    cad.doc.Utility = SimpleNamespace(TranslateCoordinates=Mock(side_effect=RuntimeError("No transformation")))
    cad.doc.Views = Mock()
    assert not cad.save_named_view("invalid")["success"]
    cad.doc.Views.Add.assert_not_called()


@pytest.fixture
def twisted(cad):
    doc = cad.doc
    doc.variables.update(
        VIEWCTR=(88, 66, 0), VIEWTWIST=5.639684198386302, VIEWSIZE=124, SCREENSIZE=(1844, 1000),
        TARGET=(0, 0, 0), VIEWDIR=(0, 0, 1), CMDACTIVE=0,
    )
    doc.Utility = SimpleNamespace(TranslateCoordinates=Mock(return_value=(110, 0, 0)))
    entry = SimpleNamespace(
        Name=None, Handle="B1", Center=[110, 0], Width=228.79, Height=124, Direction=[0, 0, 1],
        Target=[0, 0, 0], Delete=Mock(),
    )
    doc.Views = Mock(Count=0)

    def record(command):
        prefix, option, entry.Name = command.splitlines()
        assert prefix == "_.-VIEW" and option == "_Save"
        assert entry.Name.startswith("MCPV") and len(entry.Name) <= 31 and entry.Name.isalnum()
        doc.Views.Count = 1

    def lookup(key):
        assert doc.Views.Count == 1 and key in (0, entry.Name)
        return entry

    doc.SendCommand = Mock(side_effect=record)
    doc.Views.Item.side_effect = lookup
    return entry


def test_save_twisted_view_uses_native_capture_and_renames_the_exact_record(cad, twisted):
    name = "端盖 斜视图 A"
    result = cad.save_named_view(name)
    assert result["success"] and result["handle"] == twisted.Handle
    cad.doc.Utility.TranslateCoordinates.assert_called_once_with([88, 66, 0], 0, 2, False)
    assert twisted.Name == name and twisted.Width == pytest.approx(124 * 1844 / 1000)
    assert name not in cad.doc.SendCommand.call_args.args[0]
    assert not cad.save_named_view("端盖 斜视图 a")["success"]
    cad.doc.SendCommand.assert_called_once()
    twisted.Delete.assert_not_called()


@pytest.mark.parametrize("name", ["", " ", "one\nsecond", "bad\rname", "a\0b"])
def test_invalid_view_name_never_reaches_command(cad, twisted, name):
    assert not cad.save_named_view(name)["success"]
    cad.doc.SendCommand.assert_not_called()


def test_camera_mismatch_removes_only_our_temporary_view(cad, twisted):
    twisted.Center = [91, 66]
    result = cad.save_named_view("Invalid")
    assert not result["success"] and "center" in result["message"]
    twisted.Delete.assert_called_once_with()
    cad.doc.SendCommand.assert_called_once()


def test_lost_view_capture_acknowledgement_never_replays_command(cad, twisted):
    cad.doc.SendCommand.side_effect = RuntimeError("Server is busy")
    assert not cad.save_named_view("Unconfirmed")["success"]
    cad.doc.SendCommand.assert_called_once()
    cad.doc.Views.Item.assert_not_called()
    twisted.Delete.assert_not_called()


def test_active_document_change_leaves_view_records_untouched(cad, twisted):
    cad.doc.SendCommand.side_effect = lambda _: setattr(cad.acad, "ActiveDocument", SimpleNamespace())
    result = cad.save_named_view("Switched")
    assert not result["success"] and "MCPV" in result["message"]
    cad.doc.SendCommand.assert_called_once()
    cad.doc.Views.Item.assert_not_called()
    twisted.Delete.assert_not_called()


def test_paper_viewport_geometry_scale_and_partial_failures(cad):
    class Viewport:
        ObjectName, Handle = "AcDbViewport", "A"
        Height, Width = 50, 100
        Center, Target = (10, 20, 0), (1000, 2000, 0)
        DisplayLocked, ViewportOn, StandardScale = False, True, 0

        @property
        def ViewCenter(self):
            raise AssertionError("Not a member of AcadPViewport")

        @property
        def CustomScale(self):
            return self._scale

        @CustomScale.setter
        def CustomScale(self, factor):
            assert self.StandardScale == 1 and not self.DisplayLocked
            self._scale = factor

        def Display(self, value):
            pass  # The display request was ignored.

    vp = cad.doc.entities["A"] = Viewport()
    assert not failure_message(advanced_tools.set_viewport_properties("A", display_locked=True, custom_scale=0.02))
    props = cad.get_entity_properties("A")
    assert props["custom_scale"] == 0.02 and props["display_locked"]
    assert props["paper_bounds"] == {"min": [-40, -5, 0], "max": [60, 45, 0]}
    assert props["view_center_source"] == "target" and props["target"] == [1000, 2000, 0]
    result = cad.set_pviewport_props("A", display_locked=False, on=False)
    assert not result["success"] and result["changed"] == {"display_locked": False}
    assert "on" in result["failed"]
    assert not cad.set_pviewport_props("A", custom_scale=-1)["success"]
    vp.ViewportOn = False
    cad.doc.PaperSpace = Mock()
    cad.doc.PaperSpace.AddPViewport.return_value = vp
    result = advanced_tools.add_viewport(10, 20, 100, 50)
    assert failure_message(result) and "A" in result
    cad.doc.PaperSpace.AddPViewport.assert_called_once()
