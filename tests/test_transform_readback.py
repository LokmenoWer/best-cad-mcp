"""Ignored or partial native writes must never become verified geometry edits."""

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcp import Client

from src import cad_controller, server
from src.cad_controller import CADController
from src.cad_tools import edit_tools
from src.operation_result import failure_message


@pytest.fixture
def scene(monkeypatch):
    ctrl = object.__new__(CADController)
    ctrl._initialized = False
    ctrl.__init__()
    entity = SimpleNamespace(
        ObjectName="AcDbCircle", Handle="A1", OwnerID=10, Center=(2, 0, 0), Radius=3.0,
        Move=Mock(), Rotate=Mock(), ScaleEntity=Mock(), Delete=Mock(),
    )
    model = SimpleNamespace(ObjectID=10, Count=100_000, Item=Mock(side_effect=AssertionError("full scan")))
    axes = {"UCSXDIR": [1, 0, 0], "UCSYDIR": [0, 1, 0]}
    doc = SimpleNamespace(
        ModelSpace=model, HandleToObject=Mock(return_value=entity), GetVariable=axes.__getitem__, Regen=Mock(),
    )
    ctrl.doc = doc
    ctrl.acad = SimpleNamespace(ActiveDocument=doc, Documents=SimpleNamespace(Count=1))
    ctrl._ensure_connected = lambda: None
    ctrl._record_write = Mock()
    monkeypatch.setattr(cad_controller, "to_variant_point", lambda *p: p)
    monkeypatch.setattr(edit_tools, "ctrl", ctrl)
    monkeypatch.setattr(edit_tools, "db", Mock())
    return SimpleNamespace(ctrl=ctrl, e=entity, model=model, axes=axes, doc=doc)


@pytest.mark.parametrize(
    "tool,method,args",
    [
        ("move_entity", "Move", {"from_point": [0, 0], "to_point": [9, 9]}),
        ("rotate_entity", "Rotate", {"base_point": [0, 0], "angle": 90}),
        ("scale_entity", "ScaleEntity", {"base_point": [2, 0], "scale": 2}),
        ("delete_entity", "Delete", {}),
    ],
)
def test_ignored_write_is_an_mcp_error_and_never_retried(scene, tool, method, args):
    async def check():
        async with Client(server.mcp, mode="2026-07-28", raise_exceptions=True) as client:
            response = await client.call_tool(tool, {"handle": "A1", **args})
            assert response.is_error
            assert "Inspect" in response.content[0].text
            assert not (response.structured_content or {}).get("handles")

    asyncio.run(check())
    getattr(scene.e, method).assert_called_once()
    scene.ctrl._record_write.assert_called_once()
    edit_tools.db.delete_entity.assert_not_called()
    if method != "Delete":
        edit_tools.db.invalidate_entity_geometry.assert_called_once_with(["A1"])


def test_move_must_translate_both_endpoints_in_3d(scene):
    entity = scene.e
    entity.ObjectName = "AcDbLine"
    entity.StartPoint = (10, 20, 3)
    entity.EndPoint = (30, 40, 8)
    entity.Move.side_effect = lambda *_: setattr(entity, "StartPoint", (12, 19, 7))
    result = edit_tools.move_entity("A1", [5, 10, 2], [7, 9, 6])
    assert "Expected WCS" in failure_message(result)
    entity.Move.assert_called_once_with((5, 10, 2), (7, 9, 6))


def test_scale_circle_checks_radius_and_center_even_across_large_coordinates(scene):
    scene.e.Center = (1e9 + 2, -3e8, 0)

    def scale(*_):
        scene.e.Center = (1e9 + 4.01, -3e8, 0)
        scene.e.Radius = 6

    scene.e.ScaleEntity.side_effect = scale
    result = edit_tools.scale_entity("a1", [1e9, -3e8], 2)
    assert "Expected WCS" in failure_message(result)


@pytest.mark.parametrize("angle,x_axis,y_axis,target", [
    (90, [1, 0, 0], [0, 1, 0], [1, 1, 0]),
    (-90, [1, 0, 0], [0, 1, 0], [1, -1, 0]),
    (90, [1, 0, 0], [0, 0, 1], [1, 0, 1]),
    (360, [0, 1, 0], [0, 0, 1], [2, 0, 0]),
])
def test_rotate_uses_current_ucs_axis_and_wcs_pivot(scene, angle, x_axis, y_axis, target):
    scene.axes.update(UCSXDIR=x_axis, UCSYDIR=y_axis)
    scene.e.Rotate.side_effect = lambda *_: setattr(scene.e, "Center", target)
    result = edit_tools.rotate_entity("A1", [1, 0], angle)
    assert result.ok
    scene.e.Rotate.assert_called_once()


@pytest.mark.parametrize("kind,stride", [("AcDbPolyline", 2), ("AcDb2dPolyline", 3)])
def test_check_polyline_ocs_translation_along_normal(scene, kind, stride):
    scene.e.ObjectName = kind
    scene.e.Type = 0
    scene.e.Normal = (0, 1, 0)
    scene.e.Coordinates = (0, 0, 7, 0) if stride == 2 else (0, 0, 999, 7, 0, 999)
    scene.e.Elevation = 3.0
    scene.e.Move.side_effect = lambda *_: setattr(scene.e, "Elevation", 8)
    assert edit_tools.move_entity("A1", [0, 0], [0, 5]).ok
    assert failure_message(edit_tools.move_entity("A1", [0, 0], [0, 5]))


@pytest.mark.parametrize("factor", [0, -1, float("inf"), float("nan")])
def test_invalid_scale_never_reaches_native_object(scene, factor):
    assert failure_message(edit_tools.scale_entity("A1", [0, 0], factor))
    scene.e.ScaleEntity.assert_not_called()
    edit_tools.db.invalidate_entity_geometry.assert_not_called()


def test_cannot_write_to_mismatched_handle(scene):
    scene.e.Handle = "B9"
    assert failure_message(edit_tools.scale_entity("A1", [0, 0], 2))
    assert failure_message(edit_tools.delete_entity("A1"))
    scene.e.ScaleEntity.assert_not_called()
    scene.e.Delete.assert_not_called()


@pytest.mark.parametrize("retained", [True, False])
def test_delete_requires_both_count_and_handle_evidence_without_a_space_scan(scene, retained):
    def delete():
        scene.model.Count -= 1
        if not retained:
            scene.doc.HandleToObject.side_effect = RuntimeError("Object was erased")

    scene.e.Delete.side_effect = delete
    result = edit_tools.delete_entity("A1")
    scene.e.Delete.assert_called_once()
    scene.model.Item.assert_not_called()
    if retained:
        assert "still present" in failure_message(result)
        edit_tools.db.delete_entity.assert_not_called()
    else:
        assert not failure_message(result)
        edit_tools.db.delete_entity.assert_called_once_with("A1")
