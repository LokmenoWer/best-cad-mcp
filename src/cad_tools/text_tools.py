"""CAD MCP Tools — Text, MText, leaders, tables, text styles."""
from typing import Optional, List, Tuple, Any
import win32com.client
import pythoncom
from src.operation_result import controller_message as _controller_message
from src.cad_controller import get_controller
from src.cad_database import get_database
from src.cad_utils import prepare_drawing_layer as _prepare_drawing_layer
from src.cad_utils import format_success, com_get as _com_get, com_set as _com_set

ctrl = get_controller()
db = get_database()


def _normalize_points(points: List[Any]) -> List[Tuple[float, float, float]]:
    if not points:
        return []
    if isinstance(points[0], (list, tuple)):
        normalized = []
        for p in points:
            if not isinstance(p, (list, tuple)):
                raise ValueError(
                    "points must be either a flat [x1,y1,z1,...] list or a nested [[x,y,z],...] list"
                )
            if len(p) < 2:
                raise ValueError("每个点至少需要 x,y 坐标")
            z = p[2] if len(p) > 2 else 0.0
            normalized.append((float(p[0]), float(p[1]), float(z)))
        return normalized
    if any(isinstance(p, (list, tuple)) for p in points):
        raise ValueError(
            "points must be either a flat [x1,y1,z1,...] list or a nested [[x,y,z],...] list"
        )
    if len(points) % 3 != 0:
        raise ValueError("点列表必须是 [x1,y1,z1, x2,y2,z2, ...] 或 [[x,y,z], ...]")
    return [
        (float(points[i]), float(points[i+1]), float(points[i+2]))
        for i in range(0, len(points), 3)
    ]


def _extract_handle_or_error(result: Any, action: str) -> Tuple[Optional[str], Optional[str]]:
    if isinstance(result, dict):
        if not result.get("success", False):
            return None, f"{action}失败: {result.get('message', result)}"
        handle = result.get("handle") or result.get("new_handle")
    else:
        handle = getattr(result, "Handle", None)
    if not handle:
        return None, f"{action}失败: 未返回实体句柄"
    return str(handle), None


def _select_text_entities(ss_name: str = "MCP_TEXT_SEARCH_SS"):
    ss = ctrl.create_selection_set(ss_name)
    filter_type = win32com.client.VARIANT(
        pythoncom.VT_ARRAY | pythoncom.VT_I2, [0])
    filter_data = win32com.client.VARIANT(
        pythoncom.VT_ARRAY | pythoncom.VT_VARIANT, ["TEXT,MTEXT,ATTDEF"])
    ss.Select(5, None, None, filter_type, filter_data)
    return ss


def create_text_style(name: str, font: str = "Arial",
                      height: float = 0.0, width: float = 1.0) -> str:
    """创建文字样式（设置字体、高度等）。

    Args:
        name:   样式名称
        font:   字体名称（如 Arial, SimSun, Romans）
        height: 默认文字高度（0=每次提示输入高度）
        width:  宽度因子（1=正常宽度）
    """
    r = ctrl.create_text_style(name, font, height, width)
    return _controller_message(r)


def set_current_text_style(name: str) -> str:
    """设置当前文字样式。

    Args:
        name: 文字样式名称
    """
    r = ctrl.set_current_text_style(name)
    return _controller_message(r)


def get_text_styles() -> str:
    """列出所有文字样式。"""
    styles = ctrl.get_text_styles()
    if not styles:
        return "无文字样式"
    lines = [f"共 {len(styles)} 个文字样式:"]
    for i, s in enumerate(styles):
        lines.append(f"  [{i}] {s['name']:<20s} 字体:{s['font_file']:<20s} "
                     f"高度:{s['height']} 宽度:{s['width']}")
    return "\n".join(lines)


def add_leader(points: List[Any], annotation: Optional[str] = None,
               layer: Optional[str] = None) -> str:
    """绘制引线标注。

    Args:
        points:     引线顶点列表 [x1,y1,z1, x2,y2,z2, ...] 或 [[x,y,z], ...]，至少2个点
        annotation: 引线末端注释文字（可选）
        layer:      图层名称
    """
    try:
        pts = _normalize_points(points)
    except (TypeError, ValueError) as e:
        return f"错误: {e}"
    if len(pts) < 2:
        return "错误: 至少需要2个引线点（6个值）"
    if error := _prepare_drawing_layer(ctrl, layer):
        return error
    leader = ctrl.add_leader(pts, annotation)
    handle, error = _extract_handle_or_error(leader, "绘制引线")
    if error:
        return error
    return format_success("已绘制引线", handle=handle)


def add_mleader(text: str, points: List[Any],
                layer: Optional[str] = None,
                text_height: Optional[float] = None,
                arrow_type: Optional[int] = None,
                arrow_size: Optional[float] = None,
                attachment_side: Optional[str] = None,
                attachment_type: Optional[int] = None,
                landing_length: Optional[float] = None,
                text_direction: Optional[Any] = None,
                text_rotation_deg: Optional[float] = None,
                style_name: Optional[str] = None) -> str:
    """绘制多重引线（带文字内容）。

    Args:
        text:   引线文字内容
        points: 引线顶点列表 [x1,y1,z1, x2,y2,z2, ...] 或 [[x,y,z], ...]
        layer:  图层名称
    """
    try:
        pts = _normalize_points(points)
    except (TypeError, ValueError) as e:
        return f"错误: {e}"
    if len(pts) < 2:
        return "错误: 至少需要2个点（6个值）"
    if error := _prepare_drawing_layer(ctrl, layer):
        return error
    options = {
        "text_height": text_height, "arrow_type": arrow_type,
        "arrow_size": arrow_size, "attachment_side": attachment_side,
        "attachment_type": attachment_type, "landing_length": landing_length,
        "text_direction": text_direction, "text_rotation_deg": text_rotation_deg,
        "style_name": style_name,
    }
    ml = ctrl.add_mleader(
        text, pts, **{name: value for name, value in options.items() if value is not None}
    )
    handle, error = _extract_handle_or_error(ml, "绘制多重引线")
    if error:
        return f"ERROR: {error}"
    bbox = ctrl.get_bounding_box(handle)
    if not bbox.get("success"):
        return f"ERROR: 多重引线已创建但包围盒读取失败: {bbox.get('message', bbox)}"
    return format_success(
        f"已绘制多重引线 '{text}'", handle=handle, bbox=bbox.get("bbox"),
        width=bbox.get("width"), height=bbox.get("height"),
        next_tools="get_bounding_box",
    )


def add_table(insert_x: float, insert_y: float, rows: int, columns: int,
              row_height: float = 1.0, column_width: float = 5.0,
              insert_z: float = 0.0, layer: Optional[str] = None) -> str:
    """在图纸中插入表格。

    Args:
        insert_x:     插入点 X 坐标
        insert_y:     插入点 Y 坐标
        rows:         行数
        columns:      列数
        row_height:   行高
        column_width: 列宽
        insert_z:     插入点 Z 坐标
        layer:        图层名称
    """
    if error := _prepare_drawing_layer(ctrl, layer):
        return error
    table = ctrl.add_table((insert_x, insert_y, insert_z), rows, columns,
                           row_height, column_width)
    handle = str(table.Handle)
    layout = ctrl.get_table_layout(handle, check_collisions=True)
    if not layout.get("success"):
        return f"ERROR: 表格已创建但布局读取失败: {layout.get('message', layout)}"
    return format_success(
        f"已插入 {rows}×{columns} 表格", handle=handle,
        actual_row_heights=layout.get("actual_row_heights"),
        bbox=layout.get("bbox"), collision_count=layout.get("collision_count"),
        collisions=layout.get("collisions"),
    )


def edit_table_cell(table_handle: str, row: int, col: int,
                    text: str, auto_row_height: Optional[bool] = None,
                    minimum_row_height: Optional[float] = None,
                    check_collisions: bool = True) -> str:
    """编辑表格中指定单元格的文字。

    Args:
        table_handle: 表格句柄
        row:          行号（从0开始）
        col:          列号（从0开始）
        text:         要设置的文字
    """
    result = ctrl.edit_table_cell(
        table_handle, row, col, text, auto_row_height=auto_row_height,
        minimum_row_height=minimum_row_height, check_collisions=check_collisions,
    )
    if not result.get("success"):
        return f"ERROR: {result.get('message', '编辑表格失败')}"
    return format_success(
        f"已设置表格[{row},{col}] = '{text}'", handle=table_handle,
        actual_row_heights=result.get("actual_row_heights"),
        bbox=result.get("bbox"), collision_count=result.get("collision_count"),
        collisions=result.get("collisions"),
    )


def format_table(table_handle: str,
                 column_widths: Optional[List[float]] = None,
                 row_heights: Optional[List[float]] = None,
                 title_text_height: Optional[float] = None,
                 header_text_height: Optional[float] = None,
                 data_text_height: Optional[float] = None,
                 auto_row_height: Optional[bool] = None,
                 minimum_row_height: Optional[float] = None,
                 cell_margin_horizontal: Optional[float] = None,
                 cell_margin_vertical: Optional[float] = None,
                 check_collisions: bool = True) -> str:
    """Format an existing table by handle without recreating its contents."""
    result = ctrl.format_table(
        table_handle,
        column_widths=column_widths,
        row_heights=row_heights,
        title_text_height=title_text_height,
        header_text_height=header_text_height,
        data_text_height=data_text_height,
        auto_row_height=auto_row_height,
        minimum_row_height=minimum_row_height,
        cell_margin_horizontal=cell_margin_horizontal,
        cell_margin_vertical=cell_margin_vertical,
        check_collisions=check_collisions,
    )
    if not result.get("success"):
        return f"ERROR: {result.get('message', 'Failed to format table.')}"
    return format_success(
        f"Formatted table {table_handle}",
        handle=table_handle,
        actual_row_heights=result.get("actual_row_heights"),
        actual_column_widths=result.get("actual_column_widths"),
        row_height_matches=result.get("row_height_matches"),
        bbox=result.get("bbox"), width=result.get("width"), height=result.get("height"),
        collision_count=result.get("collision_count"), collisions=result.get("collisions"),
    )


def find_text(pattern: str, highlight_color: int = 1) -> str:
    """在图纸中搜索包含指定文本模式的所有文字实体。

    Args:
        pattern:         要搜索的文本模式
        highlight_color: 高亮颜色 (1=红, 2=黄, 3=绿)
    """
    try:
        ctrl._ensure_connected()
        if not ctrl.has_document:
            return "错误: 无打开的文档"
        ctrl.doc = ctrl.acad.ActiveDocument
        entities = []
        ss = None
        try:
            ss = _select_text_entities()
            for ent in ss:
                try:
                    text = _com_get(ent, "TextString", None)
                    if text and pattern in text:
                        entities.append({
                            "handle": _com_get(ent, "Handle", ""),
                            "text": text,
                            "layer": _com_get(ent, "Layer", "0"),
                        })
                        if highlight_color and _com_set(ent, "Color", highlight_color):
                            ctrl._record_write()
                        if len(entities) >= 20:
                            break
                except Exception:
                    pass
        finally:
            if ss is not None:
                try:
                    ss.Delete()
                except Exception:
                    pass
        if not entities:
            return f"未找到包含 '{pattern}' 的文字"
        lines = [f"找到 {len(entities)} 处 '{pattern}':"]
        for e in entities[:20]:
            lines.append(f"  {e['handle']}: '{e['text']}' (图层:{e['layer']})")
        if len(entities) > 20:
            lines.append(f"  ... 及其他 {len(entities)-20} 处")
        return "\n".join(lines)
    except Exception as e:
        return f"搜索文字失败: {e}"


def replace_text(find: str, replace: str) -> str:
    """替换图纸中所有匹配的文字。

    Args:
        find:    要查找的文本
        replace: 替换为的文本
    """
    try:
        ctrl._ensure_connected()
        if not ctrl.has_document:
            return "错误: 无打开的文档"
        ctrl.doc = ctrl.acad.ActiveDocument
        count = 0
        ss = None
        try:
            ss = _select_text_entities()
            for ent in ss:
                try:
                    text = _com_get(ent, "TextString", None)
                    if text and find in text:
                        ent.TextString = text.replace(find, replace)
                        count += 1
                except Exception:
                    pass
        finally:
            if ss is not None:
                try:
                    ss.Delete()
                except Exception:
                    pass
        return format_success(f"已替换 {count} 处 '{find}' → '{replace}'")
    except Exception as e:
        return f"替换文字失败: {e}"
