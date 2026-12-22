"""Creation receipts and transform readback against isolated ActiveX-like objects."""

import math
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src import cad_controller, transform_checks
from src.cad_tools import drawing_tools as draw
from src.document_scope import document_scope
from src.operation_result import failure_message, output_handles


@pytest.fixture
def cad(monkeypatch):
    entity = SimpleNamespace(Handle="A1", Layer="Parts", Color=256)
    axes = {"UCSXDIR": (1, 0, 0), "UCSYDIR": (0, 1, 0)}
    doc = SimpleNamespace(ModelSpace=Mock(), HandleToObject=Mock(return_value=entity), GetVariable=axes.__getitem__)
    ctrl = object.__new__(cad_controller.CADController)
    ctrl.doc = doc
    ctrl.acad = SimpleNamespace(ActiveDocument=doc, Documents=SimpleNamespace(Count=1))
    ctrl._get_active_autocad = Mock(side_effect=AssertionError("Offline fixture must not attach to AutoCAD"))
    cache = Mock()
    cache.upsert_entity.return_value = True
    monkeypatch.setattr(cad_controller, "to_variant_point", lambda *coords: coords)
    monkeypatch.setattr(cad_controller, "to_variant_array", tuple)
    monkeypatch.setattr(draw, "ctrl", ctrl)
    monkeypatch.setattr(draw, "db", cache)
    with document_scope(invalidate=cache.mark_scan_stale):
        yield SimpleNamespace(ctrl=ctrl, space=doc.ModelSpace, entity=entity, cache=cache)


@pytest.mark.parametrize(
    "tool,args,method,kind,key,value",
    [
        (draw.draw_arc, (3, 4, 2, 0, 90), "AddArc", "Arc", "end_parameter", math.pi / 2),
        (draw.draw_ellipse, (2, 3, 6, 2, 0.5), "AddEllipse", "Ellipse", "minor_axis", [-1, 3]),
        (draw.draw_ellipse_arc, (0, 0, 4, 0, 0.5, 30, 90), "AddEllipse", "Ellipse", "is_arc", True),
        (draw.draw_point, (2, 3, 9), "AddPoint", "Point", "point", [2, 3, 9]),
        (draw.draw_mline, ([1, 2, 3, 4],), "AddMLine", "MLine", "vertices", [(1, 2), (3, 4)]),
        (draw.draw_tolerance, ("A", 2, 3, 4, 0, 1), "AddTolerance", "Tolerance", "direction", [0, 1, 0]),
        (draw.add_shape, ("MARK", 2, 3, 4, 1.5, 90), "AddShape", "Shape", "rotation", 90),
    ],
)
def test_only_confirmed_native_creations_are_cached(cad, tool, args, method, kind, key, value):
    add = getattr(cad.space, method)
    assert failure_message(tool(*args, layer=" "))
    add.assert_not_called()
    add.side_effect = [RuntimeError("creation failed"), SimpleNamespace(Handle=" "), cad.entity]
    for message in ("creation failed", "no entity handle"):
        with pytest.raises(RuntimeError, match=message):
            tool(*args)
        cad.cache.upsert_entity.assert_not_called()
    result = tool(*args, color="red")
    assert output_handles(result) == ["A1"] and add.call_count == 3
    cad.cache.upsert_entity.assert_called_once()
    call = cad.cache.upsert_entity.call_args
    assert call.args[0] == "A1" and call.args[2] == "AcDb" + kind
    assert call.kwargs["layer"] == "Parts" and call.kwargs["color"] == 1
    assert call.kwargs["geometry"][key] == value


@pytest.mark.parametrize("outcome", [False, RuntimeError("cache offline")])
def test_cache_failure_preserves_created_handle_and_warns_against_replay(cad, outcome):
    cad.space.AddPoint.return_value = cad.entity
    cad.cache.upsert_entity.side_effect = [outcome]
    result = draw.draw_point(1, 2, 3)
    assert output_handles(result) == ["A1"] and result.fields["geometry_cache"] == "stale"
    assert "重新扫描" in result.fields["warning"]
    cad.space.AddPoint.assert_called_once()
    cad.cache.mark_scan_stale.assert_called_once()


@pytest.mark.parametrize(
    "tool,args",
    [
        (draw.draw_text, ("A", 1, 2)),
        (draw.draw_mtext, ("A", 1, 2)),
        (draw.draw_donut, (0, 0, 1, 2)),
        (draw.draw_spline, ([0, 1, 2, 3, 4, 5],)),
        (draw.draw_ray, (0, 0)),
        (draw.draw_xline, (0, 0)),
    ],
)
def test_layer_and_document_refusals_never_return_handles(cad, tool, args):
    cad.ctrl.acad.Documents.Count = 0
    for kwargs in ({"color": "not a color"}, {}):
        result = tool(*args, **kwargs)
        assert failure_message(result) and not output_handles(result)
    assert not cad.space.mock_calls and not cad.cache.mock_calls


@pytest.mark.parametrize("second", ["a1", "A2"])
def test_donut_needs_two_distinct_circle_handles(cad, second):
    cad.space.AddCircle.side_effect = [cad.entity, SimpleNamespace(Handle=second, Color=256)]
    result = draw.draw_donut(1, 2, 2, 4)
    assert cad.space.AddCircle.call_count == 2
    if second == "A2":
        assert output_handles(result) == ["A1", "A2"]
    else:
        assert failure_message(result) and not output_handles(result)


@pytest.mark.parametrize(
    "kind,before,after",
    [
        ("Point", {"Coordinates": (1, 2, 3)}, {"Coordinates": (2, 0, 6)}),
        ("3dPolyline", {"Type": 0, "Coordinates": (1, 2, 3, 4, 5, 6)}, {"Coordinates": (2, 0, 6, 5, 3, 9)}),
        *(
            (kind, {"InsertionPoint": (1, 2, 3)}, {"InsertionPoint": (2, 0, 6)})
            for kind in ("BlockReference", "MInsertBlock", "MText")
        ),
        *(
            (
                kind,
                dict(Center=(0, 0, 1), StartPoint=(2, 0, 1), EndPoint=(0, 2, 1), Radius=2),
                dict(Center=(1, -2, 4), StartPoint=(3, -2, 4), EndPoint=(1, 0, 4)),
            )
            for kind in ("Arc", "Ellipse")
        ),
        (
            "Region",
            {"GetBoundingBox": lambda: ((0, 0, 0), (2, 3, 4))},
            {"GetBoundingBox": lambda: ((1, -2, 3), (3, 1, 7))},
        ),
    ],
)
def test_move_checks_native_geometry_in_world_coordinates_after_each_write(cad, kind, before, after):
    entity = cad.entity
    vars(entity).update(ObjectName="AcDb" + kind, **before)
    entity.Move = Mock(side_effect=lambda *_: vars(entity).update(after))
    first = cad.ctrl.move_entity("A1", [0, 0], [1, -2, 3])
    assert first["success"] and first["geometry_verified"]
    ignored = cad.ctrl.move_entity("A1", [0, 0], [1, -2, 3])
    assert ignored["write_attempted"] and "Expected WCS" in failure_message(ignored)
    assert entity.Move.call_count == 2


@pytest.mark.parametrize("kind", ["AcDbBlockReference", "AcDbMInsertBlock"])
@pytest.mark.parametrize("operation", ["rotate", "scale"])
def test_unchanged_block_insertion_does_not_prove_rotation_or_scale(cad, kind, operation):
    anchor = (1, 2, 3)
    entity = cad.entity
    vars(entity).update(
        ObjectName=kind,
        InsertionPoint=anchor,
        Rotation=0,
        Normal=(0, 0, 1),
        XScaleFactor=-1,
        YScaleFactor=2,
        ZScaleFactor=3,
    )
    if operation == "rotate":
        entity.Rotate = write = Mock(side_effect=lambda *_: setattr(entity, "Rotation", math.pi / 2))
        change, value = cad.ctrl.rotate_entity, 90
    else:
        entity.ScaleEntity = write = Mock(
            side_effect=lambda *_: vars(entity).update(XScaleFactor=-2, YScaleFactor=4, ZScaleFactor=6)
        )
        change, value = cad.ctrl.scale_entity, 2
    assert change("A1", anchor, value)["success"]
    assert failure_message(change("A1", anchor, value))
    assert write.call_count == 2


def test_mtext_rotation_checks_direction_across_angle_wrap_in_a_tilted_plane(cad):
    cad.ctrl.doc.GetVariable = {"UCSXDIR": (0, 0, 1), "UCSYDIR": (1, 0, 0)}.__getitem__
    entity = cad.entity
    vars(entity).update(ObjectName="AcDbMText", InsertionPoint=(2, 3, 4), Normal=(0, 1, 0), Rotation=1.5 * math.pi)
    entity.Rotate = Mock(side_effect=lambda *_: setattr(entity, "Rotation", 0))
    assert cad.ctrl.rotate_entity("A1", entity.InsertionPoint, 90)["geometry_verified"]
    assert failure_message(cad.ctrl.rotate_entity("A1", entity.InsertionPoint, 90))
    assert entity.Rotate.call_count == 2


def test_missing_extents_do_not_claim_geometry_verification(cad):
    entity = cad.entity
    entity.ObjectName = "AcDbRay"
    entity.GetBoundingBox = Mock(side_effect=RuntimeError("unbounded"))
    entity.Move = Mock()
    result = cad.ctrl.move_entity("A1", [0, 0], [1, 2])
    assert result["geometry_verified"] is False
    assert not transform_checks.capture(entity, "rotate").points
    entity.GetBoundingBox.assert_called_once()


def test_invalid_input_or_changing_vertex_count_cannot_verify_a_transform(cad):
    entity = cad.entity
    vars(entity).update(ObjectName="AcDb3dPolyline", Type=0, Coordinates=(1, 2, 3, 4, 5, 6), Rotate=Mock())
    entity.Move = Mock(side_effect=lambda *_: setattr(entity, "Coordinates", (2, 2, 3)))
    assert failure_message(cad.ctrl.move_entity("A1", [0, 0], [math.nan, 0]))
    cad.ctrl.doc.GetVariable = lambda _: (1, 0, 0)
    assert failure_message(cad.ctrl.rotate_entity("A1", [0, 0], 90))
    entity.Rotate.assert_not_called()
    assert "number of control points" in failure_message(cad.ctrl.move_entity("A1", [0, 0], [1, 0]))
    entity.Move.assert_called_once()
