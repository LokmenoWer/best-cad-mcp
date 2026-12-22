"""Verify WCS point and vector semantics without a running AutoCAD instance."""

import math
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src import cad_controller
from src.cad_tools import drawing_tools as draw
from src.document_scope import UndoGroup, document_scope


@pytest.fixture
def cad(monkeypatch):
    space = Mock(spec=["AddRay", "AddXline", "AddSpline"])
    doc = SimpleNamespace(ModelSpace=space, HandleToObject=Mock())
    ctrl = object.__new__(cad_controller.CADController)
    ctrl.doc = doc
    ctrl.acad = SimpleNamespace(ActiveDocument=doc, Documents=SimpleNamespace(Count=1))
    ctrl._ensure_connected = lambda: None
    ctrl._undo_group = UndoGroup("construction", doc)
    ctrl.create_layer = Mock(side_effect=AssertionError("Invalid input must precede layer changes."))
    cache = Mock(spec=["upsert_entity", "mark_scan_stale"])
    monkeypatch.setattr(cad_controller, "to_variant_point", lambda *coords: coords)
    monkeypatch.setattr(cad_controller, "to_variant_array", tuple)
    monkeypatch.setattr(draw, "ctrl", ctrl)
    monkeypatch.setattr(draw, "db", cache)
    with document_scope(invalidate=cache.mark_scan_stale):
        yield SimpleNamespace(ctrl=ctrl, space=space, cache=cache)


def entity(name, **properties):
    return SimpleNamespace(ObjectName=name, Handle="A5", Layer="0", Color=256, **properties)


def unit(vector):
    return tuple(v / math.hypot(*vector) for v in vector)


@pytest.mark.parametrize(
    ("base", "direction", "through"),
    [
        ((10, 0, 0), (1, 0, 0), (11, 0, 0)),
        ((10, -8, 7), (3, 4, -2), (13, -4, 5)),
        ((0, 0, 0), (-2, 0, 1), (-2, 0, 1)),
        ((2, 1, 3), (2, 1, 3), (4, 2, 6)),
    ],
)
def test_ray_converts_direction_into_a_wcs_point_and_reads_native_properties(cad, base, direction, through):
    def add_ray(p1, p2):
        vector = unit(tuple(b - a for a, b in zip(p1, p2)))
        ray = entity("AcDbRay", BasePoint=p1, DirectionVector=vector)
        cad.ctrl.doc.HandleToObject.return_value = ray
        return ray

    cad.space.AddRay.side_effect = add_ray
    assert draw.draw_ray(*base, *direction).ok
    cad.space.AddRay.assert_called_once_with(base, through)
    expected = list(unit(direction))
    assert cad.cache.upsert_entity.call_args.kwargs["geometry"] == {"origin": list(base), "direction": expected}
    props = cad.ctrl.get_entity_properties("A5")
    assert props["base_point"] == list(base)
    assert props["direction_vector"] == expected


@pytest.mark.parametrize("sign", [1, -1])
def test_xline_keeps_two_wcs_points_and_accepts_both_native_orientations(cad, sign):
    base, through = (10, -3, 4), (13, 1, 4)
    vector = (0.6 * sign, 0.8 * sign, 0)
    second = tuple(a + v for a, v in zip(base, vector))
    line = entity("AcDbXLine", BasePoint=base, DirectionVector=vector, SecondPoint=second)
    cad.space.AddXline.return_value = line
    cad.ctrl.doc.HandleToObject.return_value = line
    assert draw.draw_xline(*base, *through).ok
    cad.space.AddXline.assert_called_once_with(base, through)
    assert cad.cache.upsert_entity.call_args.kwargs["geometry"] == {"point1": list(base), "point2": list(second)}
    props = cad.ctrl.get_entity_properties("A5")
    assert props["base_point"] == list(base)
    assert props["direction_vector"] == list(vector)


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        (draw.draw_ray, (10, 0, 0, 0, 0, 0)),
        (draw.draw_ray, (1e20, 0, 0, 1, 1, 0)),
        (draw.draw_ray, (math.inf, 0)),
        (draw.draw_ray, (0, 0, 0, math.nan)),
        (draw.draw_xline, (10, 2, 3, 10, 2, 3)),
        (draw.draw_xline, (0, 0, 0, 1, math.inf, 3)),
        (draw.draw_spline, ([1, 2, 3, 4, 5, 6, 7],)),
        (draw.draw_spline, ([0, 0, 0, 3, 4, 0], (0, math.inf, 0))),
    ],
)
def test_invalid_inputs_do_not_create_layers_or_geometry(cad, tool, args):
    assert not tool(*args, layer="unused").ok
    cad.ctrl.create_layer.assert_not_called()
    assert not cad.space.mock_calls
    assert not cad.ctrl._undo_group.wrote
    cad.cache.upsert_entity.assert_not_called()


def assert_partial_creation(cad, method):
    method.assert_called_once()
    assert cad.ctrl._undo_group.wrote
    cad.cache.mark_scan_stale.assert_called()
    cad.cache.upsert_entity.assert_not_called()


@pytest.mark.parametrize(
    ("ray", "field", "wrong"),
    [
        (True, "ObjectName", "AcDbXline"),
        (True, "BasePoint", (-10, 0, 0)),
        (True, "DirectionVector", (-1, 0, 0)),
        (True, "DirectionVector", (0, 0, 0)),
        (False, "DirectionVector", (0, 1, 0)),
        (False, "SecondPoint", (11, 1, 0)),
        (False, "SecondPoint", (math.nan, 0, 0)),
    ],
)
def test_incorrect_construction_geometry_is_recorded_but_never_cached(cad, ray, field, wrong):
    method = cad.space.AddRay if ray else cad.space.AddXline
    native = entity(
        "AcDbRay" if ray else "AcDbXline", BasePoint=(10, 0, 0), DirectionVector=(1, 0, 0), SecondPoint=(11, 0, 0)
    )
    setattr(native, field, wrong)
    method.return_value = native
    with pytest.raises(RuntimeError, match="A5"):
        if ray:
            draw.draw_ray(10, 0)
        else:
            draw.draw_xline(10, 0, 0, 11, 0, 0)
    assert_partial_creation(cad, method)


FIT = (0, 0, 0, 2, 4, 0, 4, 0, 0, 6, 3, 0)
ZERO = (0, 0, 0)


@pytest.mark.parametrize(
    ("start", "end"),
    [(None, None), ((0, 3, 0), None), (None, (4, 0, 0)), ((0, 3, 0), (4, 0, 0)), (ZERO, ZERO)],
)
def test_spline_tangents_are_independent_and_native_scale_is_preserved(cad, start, end):
    actual_fit = (*FIT[:-1], 1e-10)
    native = entity("AcDbSpline", FitPoints=actual_fit, Closed=False)
    if start and any(start):
        native.StartTangent = unit(start)
    if end and any(end):
        native.EndTangent = unit(end)
    cad.space.AddSpline.return_value = native
    assert draw.draw_spline(list(FIT), start, end).ok
    cad.space.AddSpline.assert_called_once_with(FIT, start or ZERO, end or ZERO)
    assert cad.cache.upsert_entity.call_args.kwargs["geometry"] == {
        "fit_points": [actual_fit[i : i + 3] for i in range(0, len(FIT), 3)],
        "start_tangent": list(native.StartTangent) if start and any(start) else None,
        "end_tangent": list(native.EndTangent) if end and any(end) else None,
        "closed": False,
        "is_closed": False,
    }


@pytest.mark.parametrize(
    ("field", "value"),
    [("StartTangent", (0, -1, 0)), ("EndTangent", (0, 1, 0)), ("FitPoints", FIT[:-3])],
)
def test_spline_readback_rejects_lost_tangents_and_fit_points(cad, field, value):
    native = entity("AcDbSpline", FitPoints=FIT, Closed=False, StartTangent=(0, 1, 0), EndTangent=(1, 0, 0))
    setattr(native, field, value)
    cad.space.AddSpline.return_value = native
    with pytest.raises(RuntimeError, match=f"A5.*{field}"):
        draw.draw_spline(list(FIT), (0, 1, 0), (1, 0, 0))
    assert_partial_creation(cad, cad.space.AddSpline)


def test_direct_controller_methods_return_native_entities(cad):
    ray = entity("AcDbRay", BasePoint=(10, 0, 0), DirectionVector=(1, 0, 0))
    line = entity("AcDbXline", BasePoint=ZERO, DirectionVector=(1, 0, 0), SecondPoint=(1, 0, 0))
    spline = entity("AcDbSpline", FitPoints=FIT, Closed=False)
    cad.space.AddRay.return_value = ray
    cad.space.AddXline.return_value = line
    cad.space.AddSpline.return_value = spline
    assert cad.ctrl.add_ray((10, 0, 0), (1, 0, 0)) is ray
    assert cad.ctrl.add_xline(ZERO, (2, 0, 0)) is line
    assert cad.ctrl.add_spline([FIT[i : i + 3] for i in range(0, len(FIT), 3)]) is spline
