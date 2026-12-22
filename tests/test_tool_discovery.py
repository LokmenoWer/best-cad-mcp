"""Profile-aware natural language retrieval against actual registrations."""

import asyncio
import re
from unittest.mock import patch

from mcp import Client
import pytest

from src import server
from src.operation_result import OperationText
from src.tool_catalog import AGENT_TOOLS
from src.tool_routing import ToolRouter


TASKS = """
修改标注尺寸文字 set_dimension_text_override
修改尺寸标注文字 set_dimension_text_override
只改标注的文字 set_dimension_text_override
将尺寸标注文本改为公差 set_dimension_text_override
把尺寸文字改成带前缀的实测值 set_dimension_text_override
恢复标注实测值 set_dimension_text_override
将尺寸标注数值改成 80 set_dimension_text_override
change dimension text set_dimension_text_override
clear the dimension text override set_dimension_text_override
edit a dimension label set_dimension_text_override
移动标注文字 set_dimension_text_position
把标注文字挪到图外 set_dimension_text_position
move dimension text set_dimension_text_position
查看标注文字 get_dimension_measurement
read dimension text get_dimension_measurement
清空选择集 clear_selection_set
删除选择集 delete_selection_set
delete selection set delete_selection_set
删除选择集中的实体 erase_selection_entities
erase selection entities erase_selection_entities
修改文字内容 set_text_properties
画文字 draw_text
draw a label draw_text
导出 PDF export_pdf
把图纸转成pdf export_pdf
将当前图纸另存为DXF export_dxf
将缓存导出为JSON export_drawing_ir
画一个半径为10的圆 draw_circle
绘制半径是20的圆弧 draw_arc
画一个矩形 draw_rectangle
画一条直线 draw_line
画封闭的多段线 draw_polyline
画正六边形 draw_polygon
绘制一个椭圆 draw_ellipse
画半径为30的圆柱体 draw_cylinder
画一个圆角矩形 fillet_polyline
复制实体 copy_entity
复制所选对象 copy_entity
移动当前实体 move_entity
旋转这个实体 rotate_entity
修改实体颜色 set_entity_properties
批量删除多个实体 delete_entities
删除实体 delete_entity
撤销上一步 undo
新建一个图层 create_layer
获取所有图层 get_all_layers
切换当前图层 set_current_layer
查看图纸信息 get_document_info
打开DWG open_drawing
另存为新的图纸 save_drawing
列出图块 get_all_blocks
插入图块 insert_block
标注圆的半径 add_radial_dimension
给这个圆标注直径 add_diametric_dimension
标注两点之间的距离 add_linear_dimension
测量两点之间的距离 measure_distance
环形阵列 array_polar
沿圆周均布12个螺栓孔 array_polar
创建一个矩形阵列 array_rectangular
查看当前选中的实体 get_current_selection
全图扫描 scan_all_entities
按句柄局部刷新 scan_all_entities
图纸概览 summarize_drawing
检测重复线 validate_geometry
图片转CAD prepare_image_trace
预演计划 dry_run_cad_plan
检查计划 validate_cad_plan
生成修复方案 propose_repair_plan
show me a preview of this drawing render_drawing_view
draw a circle with radius 10 draw_circle
draw a circular arc with radius 30 draw_arc
draw a rectangle floor plan with dimensions draw_rectangle
add a radius dimension add_radial_dimension
copy the selected entity copy_entity
move a block move_entity
set the current layer set_current_layer
insert a block with attributes insert_block_with_attributes
list all layers get_all_layers
find duplicate lines validate_geometry
MInsert block array insert_minsert_block
inspect the polyline already selected in AutoCAD get_current_selection
array 12 bolt holes on a circle array_polar
draw a torus draw_torus
export the drawing to PDF export_pdf
draw a rounded rectangle fillet_polyline
inspect drawing scan_all_entities
open a dwg open_drawing
dry-run the CADPlan dry_run_cad_plan
run a sql query execute_query
what is the distance between these two points measure_distance
""".strip().splitlines()


@pytest.mark.parametrize("case", TASKS)
def test_natural_language_top_match(case):
    intent, expected = case.rsplit(" ", 1)
    router = server.utility_tools._router
    assert router.rank(intent, "unscanned")[0] == expected


def test_every_registered_tool_has_a_route_and_explicit_hints():
    router = server.utility_tools._router
    tools = server._registered_tools()
    assert set(router.routes) == {tool.name for tool in tools}
    assert router.disabled == set(server._DISABLED_TOOL_NAMES)
    for tool in tools:
        name = tool.name
        assert router.rank(name, "new") == [name]
        assert f"Tool: {name}" in router.help(name)
        assert tool.annotations is not None
        assert isinstance(tool.annotations.read_only_hint, bool)
        assert isinstance(tool.annotations.destructive_hint, bool)
        assert isinstance(tool.annotations.idempotent_hint, bool)
        assert not (tool.annotations.read_only_hint and tool.annotations.destructive_hint)
    by_name = {tool.name: tool.annotations for tool in tools}
    for name in (
        "delete_entity",
        "delete_entities",
        "save_drawing",
        "close_drawing",
        "send_command",
        "undo",
        "export_pdf",
        "execute_cad_plan",
        "set_drawing_password",
    ):
        assert by_name[name].destructive_hint
        assert not by_name[name].idempotent_hint
    for name in ("draw_circle", "find_text", "check_interference", "get_extension_dictionary"):
        assert not by_name[name].read_only_hint
    for name in ("get_entity_properties", "dry_run_cad_plan", "get_tool_help"):
        assert by_name[name].read_only_hint


def test_compact_profile_routing_and_overrides(monkeypatch):
    monkeypatch.setenv("CAD_MCP_TOOL_PROFILE", "agent")
    monkeypatch.delenv("CAD_MCP_TOOLS_INCLUDE", raising=False)
    monkeypatch.delenv("CAD_MCP_TOOLS_EXCLUDE", raising=False)
    assert len(AGENT_TOOLS) == 63
    assert "send_command" not in AGENT_TOOLS
    registered = server._registered_tools()
    assert {tool.name for tool in registered if server._tool_enabled(tool.name)} == AGENT_TOOLS
    monkeypatch.setenv("CAD_MCP_TOOLS_INCLUDE", "draw_torus send_command")
    monkeypatch.setenv("CAD_MCP_TOOLS_EXCLUDE", "send_command export_pdf")
    router = ToolRouter()
    for tool in registered:
        if server._tool_enabled(tool.name):
            router.register(tool.name, tool.description, tool.annotations, getattr(server, tool.name).__doc__)
        else:
            router.disable(tool.name)
    assert router.rank("画圆环体", "new")[0] == "draw_torus"
    assert router.rank("删除实体", "scanned")[0] == "delete_entities"
    assert router.rank("export_pdf", "new") == []
    assert router.rank("unrelated-unknown-request", "partial") == []
    for task in (
        "图片转cad",
        "help with complex assembly drawing and dimensions",
        "inspect current selection",
        "draw a line",
        "导出PDF",
        "raw command",
        "validate geometry",
    ):
        recommendation = router.recommend(task, 8, "unscanned")
        assert router.visible(recommendation), recommendation
        assert "send_command" not in recommendation
        assert "export_pdf" not in recommendation
        assert set(re.findall(r"^\d+\. (\w+)", recommendation, re.M)) <= set(router.routes)


def test_drawing_state_is_local_and_affects_next_step():
    recommend = server.utility_tools.recommend_cad_tools
    assert "1. create_new_drawing" in recommend("下一步", 1, "new")
    assert "1. build_drawing_ir" in recommend("下一步", 1, "scanned")
    with patch.object(server.utility_tools.db, "get_scan_state", return_value={"complete": False}):
        assert "next_offset" in recommend("下一步")
    with patch.object(server.utility_tools.db, "get_scan_state", return_value={"stale": True}):
        assert "1. scan_all_entities" in recommend("下一步")
    with pytest.raises(ValueError):
        recommend("draw a square", drawing_state="invalid")


def test_native_wire_receipt_distinguishes_source_output_and_scan_continuation():
    async def exercise():
        async with Client(server.mcp, mode="2026-07-28", raise_exceptions=True) as client:
            copy = await client.call_tool("copy_entity", {"handle": "A1"})
            scan = await client.call_tool("scan_all_entities", {})
            return copy, scan

    with (
        patch.object(
            server.edit_tools, "copy_entity", return_value=OperationText("OK", source_handle="A1", new_handle="B2")
        ),
        patch.object(
            server.query_tools,
            "scan_all_entities",
            return_value=OperationText("page 1", scan={"scan_id": "s1", "next_offset": 50}),
        ),
    ):
        copy, scan = asyncio.run(exercise())
    assert not copy.is_error and not scan.is_error
    assert copy.structured_content == {"result": "OK", "handles": ["B2"], "source_handles": ["A1"]}
    assert scan.structured_content == {"result": "page 1", "scan": {"scan_id": "s1", "next_offset": 50}}
