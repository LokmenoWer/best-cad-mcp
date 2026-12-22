"""Opt-in live AutoCAD verification for the block-aware quantity workflow.

Set CAD_MCP_RUN_LIVE=1 and run pytest -m autocad_com tests/test_block_expansion_live.py.
Use the same opt-in as the other desktop tests. Only close our temporary file by path.
"""
from __future__ import annotations

import os
import uuid

import pytest
from unittest.mock import patch

pytestmark = pytest.mark.autocad_com


def _variant_point(x=0.0, y=0.0, z=0.0):
    import pythoncom
    import win32com.client
    return win32com.client.VARIANT(
        pythoncom.VT_ARRAY | pythoncom.VT_R8, [float(x), float(y), float(z)]
    )


def _variant_doubles(values):
    import pythoncom
    import win32com.client
    return win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, list(values))


def _rectangle(space, x=0.0, y=0.0, width=10.0, height=10.0):
    polyline = space.AddLightWeightPolyline(_variant_doubles([
        x, y, x + width, y, x + width, y + height, x, y + height,
    ]))
    polyline.Closed = True
    return polyline


@pytest.fixture
def live_drawing(tmp_path):
    if os.environ.get("CAD_MCP_RUN_LIVE") != "1":
        pytest.skip("Set CAD_MCP_RUN_LIVE=1 to run the isolated AutoCAD integration tests")
    from src.cad_controller import get_controller
    from src.document_scope import document_scope

    controller = get_controller()
    assert controller.connect(), controller.last_com_error
    assert controller.list_open_documents().get("count") == 0, "Use an empty AutoCAD session."
    path = tmp_path / "block-expansion.dwg"
    created = controller.create_drawing()
    assert created.get("success"), created
    with document_scope() as scope:
        scope.check(controller.doc)
        info = controller.get_document_info()
        assert info["unsaved_drawing_id"] == created["unsaved_drawing_id"] and info["entity_count"] == 0
        saved = controller.save_drawing(str(path))
        assert saved.get("success"), saved
        try:
            yield controller.doc
        finally:
            closed = controller.close_drawing(save=False, filepath=str(path))
            assert closed.get("success") and closed.get("close_verified"), closed


@pytest.fixture
def live_query_tools(live_drawing, tmp_path):
    """Bind the live test to fresh real dependencies, not unit-test globals."""
    from src.cad_controller import CADController
    from src.cad_database import CADDatabase
    from src.cad_tools import query_tools

    controller = CADController()
    controller.acad = live_drawing.Application
    controller.doc = live_drawing
    database = CADDatabase(str(tmp_path / "live-block-expansion.db"))
    with patch.object(query_tools, "ctrl", controller), patch.object(
        query_tools, "db", database
    ):
        yield query_tools


def test_live_autocad_block_expansion_and_union_area(live_drawing, live_query_tools):
    query_tools = live_query_tools
    doc = live_drawing
    suffix = uuid.uuid4().hex[:8]
    column_name = f"KIMI_COLUMN_{suffix}"
    title_name = f"KIMI_TITLE_{suffix}"
    doc.Layers.Add("KIMI_STRUCT")

    column = doc.Blocks.Add(_variant_point(), column_name)
    column_rectangle = _rectangle(column)
    column_rectangle.Layer = "0"
    column_rectangle.Color = 0

    title = doc.Blocks.Add(_variant_point(), title_name)
    _rectangle(title, width=100, height=100)

    direct = _rectangle(doc.ModelSpace)
    direct.Layer = "KIMI_STRUCT"
    first = doc.ModelSpace.InsertBlock(_variant_point(), column_name, 1.0, 1.0, 1.0, 0.0)
    first.Layer = "KIMI_STRUCT"
    second = doc.ModelSpace.InsertBlock(_variant_point(100, 0), column_name, 1.0, 1.0, 1.0, 0.0)
    second.Layer = "KIMI_STRUCT"
    title_insert = doc.ModelSpace.InsertBlock(_variant_point(300, 0), title_name, 1.0, 1.0, 1.0, 0.0)
    title_insert.Layer = "KIMI_STRUCT"
    original_count = doc.ModelSpace.Count
    original_handles = {doc.ModelSpace.Item(index).Handle for index in range(original_count)}

    entities = query_tools.get_effective_entities(
        expand_blocks=True, layers=["KIMI_STRUCT"], exclude_blocks=[title_name],
        chord_tolerance=0.01,
    )
    result = query_tools.compute_effective_area(
        expand_blocks=True, layers=["KIMI_STRUCT"], exclude_blocks=[title_name],
        chord_tolerance=0.01, unit_to_meters=0.001,
    )

    assert entities["success"] is True
    assert entities["stats"]["virtual_entities"] == 2
    assert {item["root_insert_handle"] for item in entities["entities"] if item["is_virtual"]} == {
        first.Handle, second.Handle,
    }
    assert all(item["layer"] == "KIMI_STRUCT" for item in entities["entities"])
    assert result["success"] is True
    assert result["raw_sum_area"] == pytest.approx(300.0)
    assert result["effective_union_area"] == pytest.approx(200.0)
    assert result["overlap_area"] == pytest.approx(100.0)
    assert result["effective_union_area_m2"] == pytest.approx(0.0002)
    assert result["truncated"] is False
    assert doc.ModelSpace.Count == original_count
    assert {doc.ModelSpace.Item(index).Handle for index in range(original_count)} == original_handles
