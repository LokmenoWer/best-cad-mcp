"""The public table tools report the controller's observed layout and limitations."""

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcp import Client

from src.cad_tools import text_tools
from src.operation_result import failure_message, output_handles


@pytest.fixture
def tables(monkeypatch):
    controller = Mock()
    controller.add_table.return_value = SimpleNamespace(Handle="A4")
    controller.get_table_layout.return_value = {
        "success": True,
        "handle": "A4",
        "actual_row_heights": [12, 6],
        "actual_column_widths": [25, 25, 25],
        "layout_warnings": ["A nearby entity could not be inspected."],
    }
    monkeypatch.setattr(text_tools, "ctrl", controller)
    return controller


def test_creation_returns_actual_size_and_collision_scan_limitations(tables):
    result = text_tools.add_table(12, 30, 2, 3, row_height=6, column_width=25)
    assert result.ok and output_handles(result) == ["A4"]
    assert result.fields["actual_row_heights"] == [12, 6]
    assert result.fields["actual_column_widths"] == [25] * 3
    assert "nearby entity" in result
    assert "auto_row_height_supported" not in result
    tables.add_table.assert_called_once_with((12, 30, 0.0), 2, 3, 6, 25)


def test_partial_table_reaches_mcp_as_diagnostics_only(tables, monkeypatch):
    from src import server

    monkeypatch.setattr(server.db, "mark_scan_stale", Mock())
    partial = dict(handle="A4", phase="verify_alignment", row=1, column=2, replay_allowed=False)
    tables.add_table.return_value = {"success": False, "message": "Ignored write", **partial}

    async def exercise():
        async with Client(server.mcp, mode="2026-07-28") as client:
            return await client.call_tool("add_table", {
                "insert_x": 0, "insert_y": 0, "rows": 2, "columns": 3, "unmerge_title": True, "cell_alignment": 5,
            })

    result = asyncio.run(exercise())
    assert result.is_error and result.structured_content["partial_table"] == partial
    assert "handles" not in result.structured_content
    tables.add_table.assert_called_once_with((0, 0, 0.0), 2, 3, 1.0, 5.0, unmerge_title=True, cell_alignment=5)


@pytest.mark.parametrize("args", [
    {"rows": 0}, {"columns": -1}, {"rows": True}, {"row_height": 0}, {"column_width": -1},
    {"column_width": float("nan")}, {"insert_x": float("inf")},
    {"unmerge_title": 1}, {"cell_alignment": True}, {"cell_alignment": 10}, {"cell_alignment": 0},
])
def test_bad_dimensions_have_no_layer_or_table_side_effects(tables, args):
    opts = {"rows": 2, "columns": 3, "insert_x": 0, "insert_y": 0, "layer": "Notes", **args}
    assert failure_message(text_tools.add_table(**opts))
    assert not tables.mock_calls


@pytest.mark.parametrize("failure", ["creation", "no_handle", "lookup", "wrong_rows", "wrong_cols", "disconnected"])
def test_incomplete_creation_does_not_lose_known_handles_or_trigger_a_second_add(tables, failure):
    if failure == "creation":
        tables.add_table.return_value = {"success": False, "message": "No active drawing."}
    elif failure == "no_handle":
        tables.add_table.return_value.Handle = None
    elif failure == "lookup":
        tables.get_table_layout.return_value = {"success": False, "message": "Wrong object type."}
    elif failure == "disconnected":
        tables.get_table_layout.side_effect = RuntimeError("Disconnected")
    else:
        field = "actual_row_heights" if failure == "wrong_rows" else "actual_column_widths"
        tables.get_table_layout.return_value[field].pop()
    result = text_tools.add_table(1, 2, 2, 3)
    assert failure_message(result) and not output_handles(result)
    tables.add_table.assert_called_once()
    if failure in {"creation", "no_handle"}:
        tables.get_table_layout.assert_not_called()
    else:
        assert "A4" in result


@pytest.mark.parametrize("operation", ["edit_table_cell", "format_table"])
def test_height_fallback_and_checks_survive_to_the_public_receipt(tables, operation):
    observed = {**tables.get_table_layout.return_value, "auto_row_height_supported": False}
    observed["layout_warnings"] = ["A nearby entity could not be inspected.", "当前接口不支持持续切换自动行高。"]
    if operation == "format_table":
        observed.update(row_height_matches=True, column_width_matches=True)
        kwargs = {"row_heights": [12, 6], "column_widths": [25] * 3}
    else:
        observed["cell_text_matches"] = True
        kwargs = {"row": 1, "col": 0, "text": "支架"}
    getattr(tables, operation).return_value = observed
    tool = getattr(text_tools, operation)
    result = tool("A4", auto_row_height=False, **kwargs)
    assert result.ok and "auto_row_height_supported: False" in result
    assert "自动行高" in result and "nearby entity" in result
    assert len(observed["layout_warnings"]) == 2  # Original result is immutable to the wrapper.
    for key in ("row_height_matches", "column_width_matches", "cell_text_matches"):
        if key in observed:
            assert result.fields[key] is True
    assert "auto_row_height_supported" not in tool("A4", **kwargs)
    getattr(tables, operation).return_value = {"success": False, "message": "Native readback failed for A4."}
    failed = tool("A4", **kwargs)
    assert failure_message(failed) and "Native readback failed" in failed
    assert not output_handles(failed)
