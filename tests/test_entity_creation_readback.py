"""Exercise creation against isolated ActiveX-like objects, including silently ignored setters."""

import asyncio
from math import degrees, pi, radians
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcp import Client

from src import cad_controller
from src.cad_tools import drawing_tools as draw
from src.cad_tools import query_tools
from src.cad_understanding.plan import execute_cad_plan
from src.document_scope import UndoGroup, document_scope
from src.operation_result import failure_message


class Entity:
    Handle = "A5"
    Layer = "0"
    Color = 256
    Length = 12.5
    Closed = False
    Height = 2.5
    Rotation = 0.0

    def __init__(self, ignored=None, **properties):
        self.__dict__.update(properties, ignored=ignored)

    def __setattr__(self, key, value):
        if key != self.ignored:
            self.__dict__[key] = value


@pytest.fixture
def cad(monkeypatch):
    space = Mock(spec=["AddText", "AddMText", "AddLightWeightPolyline", "Add3DPoly"])
    doc = SimpleNamespace(ModelSpace=space)
    ctrl = object.__new__(cad_controller.CADController)
    ctrl.doc = doc
    ctrl.acad = SimpleNamespace(ActiveDocument=doc, Documents=SimpleNamespace(Count=1))
    ctrl._ensure_connected = lambda: None
    ctrl._undo_group = UndoGroup("new geometry", doc)
    cache = Mock(spec=["upsert_entity", "mark_scan_stale"])
    monkeypatch.setattr(cad_controller, "to_variant_point", lambda *coords: coords)
    monkeypatch.setattr(cad_controller, "to_variant_array", tuple)
    monkeypatch.setattr(draw, "ctrl", ctrl)
    monkeypatch.setattr(draw, "db", cache)
    monkeypatch.setattr(query_tools, "db", cache)
    with document_scope(invalidate=cache.mark_scan_stale):
        yield SimpleNamespace(ctrl=ctrl, space=space, cache=cache)


@pytest.mark.parametrize("multiline", [False, True])
@pytest.mark.parametrize("field", ["Height", "Rotation", "TextString"])
def test_silent_text_failures_stop_the_plan_and_mark_the_actual_write(cad, multiline, field):
    native = Entity(
        ignored=field,
        TextString="cut" if field == "TextString" else "cut here",
        Height=2.5 if field == "Height" else 4,
        InsertionPoint=(1, 2, 0),
        Width=0,
    )
    add = cad.space.AddMText if multiline else cad.space.AddText
    add.return_value = native
    args = {"text": "cut here", "height": 4, "rotation": 45, "insert_x": 1, "insert_y": 2}
    result = execute_cad_plan(
        {"steps": [{"op": "draw_mtext" if multiline else "draw_text", "args": args, "save_as": "$label"}]},
        allow_modify=True,
        transactional=False,
        validate_after_plan=False,
    )
    assert not result["ok"] and field in result["message"] and "A5" in result["message"], result
    assert not result["data"]["completed_steps"] and not result["handles"]
    add.assert_called_once()
    assert cad.ctrl._undo_group.wrote
    cad.cache.mark_scan_stale.assert_called()
    cad.cache.upsert_entity.assert_not_called()


@pytest.mark.parametrize("multiline", [False, True])
def test_direct_controller_still_returns_the_native_entity_and_checks_zero_rotation(cad, multiline):
    entity = Entity(TextString="pin", InsertionPoint=(1, 2, 0), Width=10)
    add = cad.space.AddMText if multiline else cad.space.AddText
    add.return_value = entity
    create = cad.ctrl.add_mtext if multiline else cad.ctrl.add_text
    kwargs = {"width": 10} if multiline else {}
    assert create("pin", 1, 2, **kwargs) is entity
    entity.Rotation = pi
    with pytest.raises(RuntimeError, match="Rotation"):
        create("pin", 1, 2, **kwargs)


def test_text_caches_native_symbols_height_angle_and_insertion(cad):
    entity = Entity(
        ignored="Rotation", Rotation=1.5 * pi, TextString="∅10 ±0.1 90°", Height=4.0000000001, InsertionPoint=(3, 4, 5)
    )
    cad.space.AddText.return_value = entity
    result = draw.draw_text("%%c10 %%p0.1 90%%d", 3, 4, height=4, rotation=-450, z=5)
    assert result.ok and result.fields["height"] == entity.Height
    assert cad.cache.upsert_entity.call_args.kwargs["geometry"] == {
        "text_string": entity.TextString,
        "insertion_point": [3, 4, 5],
        "height": entity.Height,
        "rotation": 270,
    }


def test_mtext_retains_native_formatting_paragraphs_and_wrapped_rotation(cad):
    entity = Entity(
        ignored="Rotation",
        TextString=r"{\C2;A}\P\U+4E2D\P\S1/2;",
        Rotation=-pi / 2,
        InsertionPoint=(3, 4, 0),
        Width=25,
    )
    cad.space.AddMText.return_value = entity
    result = draw.draw_mtext("{\\C2;A}\r\n中\n\\S1/2;", 3, 4, width=25, height=3, rotation=630)
    assert result.ok and result.fields["width"] == 25
    cad.space.AddMText.assert_called_once_with((3, 4, 0), 25, r"{\C2;A}\P中\P\S1/2;")
    assert cad.cache.upsert_entity.call_args.kwargs["geometry"] == {
        "text_string": entity.TextString,
        "height": 3,
        "rotation": -90,
        "insertion_point": [3, 4, 0],
        "width": 25,
    }


@pytest.mark.parametrize("actual", [None, "A", r"{\C3;A}", r"{\C2;A}\P"])
def test_mtext_formatting_is_not_discarded_during_comparison(cad, actual):
    cad.space.AddMText.return_value = Entity(TextString=actual, InsertionPoint=(0, 0, 0), Width=0)
    with pytest.raises(RuntimeError, match="TextString"):
        draw.draw_mtext(r"{\C2;A}", 0, 0)
    cad.cache.upsert_entity.assert_not_called()


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("Height", True),
        ("Height", None),
        ("Rotation", None),
        ("Rotation", float("nan")),
        ("InsertionPoint", (0, 1, 0)),
        ("InsertionPoint", (0, float("nan"), 0)),
        ("Width", None),
        ("Width", 5),
    ],
)
def test_unverified_native_geometry_never_reaches_the_cache(cad, field, bad_value):
    properties = {"TextString": "x", "Height": 1, "Rotation": 0, "Width": 10, "InsertionPoint": (0, 0, 0)}
    properties[field] = bad_value
    cad.space.AddMText.return_value = Entity(ignored=field, **properties)
    with pytest.raises(RuntimeError, match=field):
        draw.draw_mtext("x", 0, 0, width=10, height=1)
    cad.cache.upsert_entity.assert_not_called()


def test_auto_width_uses_the_native_value_in_the_cache(cad):
    cad.space.AddMText.return_value = Entity(TextString="note", InsertionPoint=(0, 0, 0), Width=8)
    result = draw.draw_mtext("note", 0, 0)
    assert result.ok and result.fields["width"] == "自动"
    assert cad.cache.upsert_entity.call_args.kwargs["geometry"]["width"] == 8


def test_transient_text_read_failure_retries_the_read_only(cad, monkeypatch):
    monkeypatch.setattr(cad_controller.time, "sleep", lambda seconds: None)

    class Busy(Entity):
        reads = 0

        @property
        def TextString(self):
            self.reads += 1
            if self.reads == 1:
                raise RuntimeError("application is busy")
            return "A"

    entity = Busy(InsertionPoint=(0, 0, 0))
    cad.space.AddText.return_value = entity
    assert draw.draw_text("A", 0, 0, rotation=30).ok
    cad.space.AddText.assert_called_once()
    assert entity.reads == 2 and entity.Rotation == radians(30)
    assert cad.cache.upsert_entity.call_args.kwargs["geometry"]["rotation"] == degrees(entity.Rotation)


@pytest.mark.parametrize(
    ("tool", "args", "closed", "method"),
    [
        (draw.draw_polyline, ([0, 0, 3, 4], False), False, "AddLightWeightPolyline"),
        (draw.draw_polyline, ([0, 0, 3, 4, 1, 2], True), True, "AddLightWeightPolyline"),
        (draw.draw_3d_polyline, ([0, 0, 0, 3, 4, 5], False), False, "Add3DPoly"),
        (draw.draw_3d_polyline, ([0, 0, 0, 3, 4, 5, 1, 2, 3], True), True, "Add3DPoly"),
        (draw.draw_rectangle, (0, 0, 3, 4), True, "AddLightWeightPolyline"),
        (draw.draw_polygon, (0, 0, 3, 4), True, "AddLightWeightPolyline"),
    ],
)
def test_all_polyline_creators_reject_an_ignored_closed_write(cad, tool, args, closed, method):
    add = getattr(cad.space, method)
    add.return_value = Entity(ignored="Closed", Closed=not closed)
    with pytest.raises(RuntimeError, match="A5.*Closed"):
        tool(*args)
    add.assert_called_once()
    assert cad.ctrl._undo_group.wrote
    cad.cache.mark_scan_stale.assert_called_once()
    cad.cache.upsert_entity.assert_not_called()
    add.return_value = Entity()
    assert tool(*args).ok
    assert add.return_value.Closed is closed
    assert cad.cache.upsert_entity.call_args.kwargs["geometry"]["closed"] is closed


@pytest.mark.parametrize("unreadable", [None, "", "False", 2])
def test_falsey_or_ambiguous_closed_values_do_not_confirm_an_open_path(cad, unreadable):
    cad.space.AddLightWeightPolyline.return_value = Entity(ignored="Closed", Closed=unreadable)
    with pytest.raises(RuntimeError, match="Closed"):
        cad.ctrl.add_polyline([0, 0, 1, 1])
    assert cad.ctrl._undo_group.wrote


def test_incomplete_coordinate_groups_never_reach_autocad(cad):
    assert failure_message(draw.draw_polyline([1, 2, 3, 4, 5]))
    assert failure_message(draw.draw_3d_polyline([1, 2, 3, 4, 5, 6, 7]))
    assert not cad.space.mock_calls and not cad.ctrl._undo_group.wrote
    cad.cache.upsert_entity.assert_not_called()


def test_mcp_reports_unverified_creations_without_success_handles(cad):
    from src import server

    cad.space.AddText.return_value = Entity(TextString="another label", InsertionPoint=(1, 2, 0))
    cad.space.AddLightWeightPolyline.return_value = Entity(ignored="Closed")

    async def run():
        async with Client(server.mcp, mode="2026-07-28") as client:
            for tool, kwargs, prop in [
                ("draw_text", {"text": "label", "insert_x": 1, "insert_y": 2}, "TextString"),
                ("draw_rectangle", {"x1": 0, "y1": 0, "x2": 2, "y2": 3}, "Closed"),
            ]:
                result = await client.call_tool(tool, kwargs)
                assert result.is_error and prop in result.content[0].text
                assert not (result.structured_content or {}).get("handles")

    asyncio.run(run())
    cad.cache.upsert_entity.assert_not_called()
