"""CAD MCP Tools — Text, MText, leaders, tables, text styles."""
from contextlib import contextmanager as _contextmanager
import math
import secrets
from typing import Optional, List, Tuple, Any
import win32com.client
import pythoncom
from src.operation_result import OperationText, controller_message as _controller_message
from src.cad_controller import get_controller, _original_entity_color, _release_selection_set
from src.cad_database import get_database
from src.document_scope import check_document as _check_document, document_scope as _document_scope
from src.cad_utils import checked_color_index as _checked_color_index, created_handle
from src.cad_utils import prepare_drawing_layer as _prepare_drawing_layer
from src.cad_utils import format_error, format_success, com_get as _com_get, com_set as _com_set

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


def _text_members(ss):
    """An incomplete native enumeration must not authorize a partial edit."""
    count = int(ss.Count)
    seen = 0
    for entity in ss:
        seen += 1
        yield entity
    if seen != count:
        raise RuntimeError(f"Expected {count} text entities, received {seen}.")


@_contextmanager
def _text_selection():
    ctrl._ensure_connected()
    if not ctrl.has_document:
        raise RuntimeError("无打开的文档")
    ctrl.doc = ctrl.acad.ActiveDocument
    _check_document(ctrl.doc)
    if not ctrl._wait_quiescent(timeout=2.0):
        raise RuntimeError("AutoCAD is busy. Text selection was not started.")
    filter_type = win32com.client.VARIANT(
        pythoncom.VT_ARRAY | pythoncom.VT_I2, [0])
    filter_data = win32com.client.VARIANT(
        pythoncom.VT_ARRAY | pythoncom.VT_VARIANT, ["TEXT,MTEXT,ATTDEF"])
    name = "MCP_TEXT_SEARCH_" + secrets.token_hex(6)
    ss = ctrl.create_selection_set(name)
    if isinstance(ss, dict):
        raise RuntimeError(ss.get("message") or "Cannot create the text selection.")
    problem = None
    try:
        ss.Select(5, None, None, filter_type, filter_data)
        if not ctrl._wait_quiescent(timeout=2.0):
            raise RuntimeError("AutoCAD did not finish text selection.")
        yield _text_members(ss)
    except Exception as exc:
        problem = exc
        raise
    finally:
        try:
            _release_selection_set(ss, ctrl._wait_quiescent)
        except Exception as cleanup:
            detail = f"{problem}. " if problem is not None else ""
            raise RuntimeError(f"{detail}Could not remove {name}: {cleanup}") from cleanup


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
        font = s["font_file"] or s.get("typeface") or ""
        face = f" 字族:{s['typeface']}" if s.get("typeface") and font != s["typeface"] else ""
        lines.append(f"  [{i}] {s['name']:<20s} 字体:{font:<20s} "
                     f"高度:{s['height']} 宽度:{s['width']}{face}")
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


def _table_receipt(message: str, handle: str, result: dict, auto_row_height: Optional[bool] = None) -> str:
    """Keep layout evidence and capability warnings visible outside the controller."""
    info = {key: result[key] for key in (
        "actual_row_heights", "actual_column_widths", "row_height_matches", "column_width_matches",
        "cell_text_matches", "bbox", "width", "height", "collision_count", "collisions",
        "layout_complete", "collision_check_complete", "actual_text_heights", "skipped_text_heights",
        "unmerge_title", "cell_alignment",
    ) if key in result}
    warnings = list(result.get("layout_warnings") or [])
    if auto_row_height is not None:
        info["auto_row_height_supported"] = result.get("auto_row_height_supported")
    if warnings:
        info["layout_warnings"] = warnings
    return format_success(message, handle=handle, **info)


def _partial_table(handle, phase, message, row=None, column=None):
    position = f" [{row},{column}]" if row is not None else ""
    return OperationText(
        f"ERROR: Table {handle} was created. {phase}{position} failed: {message} "
        "Inspect this handle before retrying to avoid a duplicate.",
        ok=False, handle=handle, phase=phase, row=row, column=column, replay_allowed=False,
    )


@_document_scope()
def add_table(insert_x: float, insert_y: float, rows: int, columns: int,
              row_height: float = 1.0, column_width: float = 5.0,
              insert_z: float = 0.0, layer: Optional[str] = None,
              unmerge_title: bool = False, cell_alignment: Optional[int] = None) -> str:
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
    if not all(type(n) is int and n > 0 for n in (rows, columns)):
        return format_error("Table rows and columns must be positive integers.")
    if not all(math.isfinite(v) for v in (insert_x, insert_y, insert_z, row_height, column_width)):
        return format_error("Table coordinates and sizes must be finite.")
    if row_height <= 0 or column_width <= 0:
        return format_error("Table row height and column width must be positive.")
    if type(unmerge_title) is not bool or (cell_alignment is not None and (
        type(cell_alignment) is not int or not 1 <= cell_alignment <= 9
    )):
        return format_error("Use a boolean unmerge_title and AcCellAlignment from 1 to 9.")
    if error := _prepare_drawing_layer(ctrl, layer):
        return error
    options = {}
    if unmerge_title:
        options["unmerge_title"] = True
    if cell_alignment is not None:
        options["cell_alignment"] = cell_alignment
    try:
        table = ctrl.add_table((insert_x, insert_y, insert_z), rows, columns, row_height, column_width, **options)
        if isinstance(table, dict) and table.get("success") is False and table.get("handle"):
            return _partial_table(table["handle"], table["phase"], table["message"], table["row"], table["column"])
        handle = created_handle(table)
    except Exception as exc:
        return format_error(f"AddTable: {exc} Inspect the drawing before retrying.")
    try:
        layout = ctrl.get_table_layout(handle, check_collisions=True)
        if not layout.get("success"):
            raise ValueError(layout.get("message", "Layout unavailable."))
        if len(layout["actual_row_heights"]) != rows or len(layout["actual_column_widths"]) != columns:
            raise ValueError(f"Expected a {rows}×{columns} table.")
    except Exception as exc:
        return _partial_table(handle, "verify_layout", str(exc))
    return _table_receipt(f"已插入 {rows}×{columns} 表格", handle, {**layout, **options})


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
        return format_error(result.get("message") or "编辑表格失败")
    return _table_receipt(f"已设置表格[{row},{col}] = '{text}'", table_handle, result, auto_row_height)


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
        return format_error(result.get("message") or "Failed to format table.")
    return _table_receipt(f"Formatted table {table_handle}", table_handle, result, auto_row_height)


@_document_scope()
def find_text(pattern: str, highlight_color: int = 1) -> str:
    """查找前 20 个匹配的文字实体。高亮会改变实体颜色，仅读取时传入 0。

    Args:
        pattern:         要搜索的文本模式
        highlight_color: 高亮颜色 (0=不高亮, 1=红, 2=黄, 3=绿)
    """
    if not pattern or "\x00" in pattern:
        return format_error("Provide a nonempty search string without embedded NULs.")
    matches, originals, rgb = [], {}, {}
    truncated = False
    verified = 0
    try:
        color = _checked_color_index(highlight_color)
        # Read the entire preview before writing. A malformed result must not
        # silently turn a partial search into a successful color edit.
        with _text_selection() as ss:
            for ent in ss:
                text = ent.TextString
                if pattern not in text:
                    continue
                if len(matches) == 20:
                    truncated = True
                    break
                handle = str(ent.Handle or "").strip()
                if not handle:
                    raise RuntimeError("AutoCAD returned a text entity without a handle.")
                matches.append((ent, handle, text, ent.Layer))
                if color:
                    restore = _original_entity_color(ent)
                    originals[handle] = restore["original_color"]
                    if "original_rgb" in restore:
                        rgb[handle] = restore["original_rgb"]
        if not matches:
            return format_success(f"未找到包含 '{pattern}' 的文字", handles=[])
        if color:
            # Validate the entire preview after releasing the native set.
            # A user may have edited a later match while the display redrew.
            _check_document(ctrl.acad.ActiveDocument)
            ctrl._require_undo_owner()
            for ent, handle, text, layer in matches:
                current = _original_entity_color(ent)
                if (ent.TextString != text or ent.Layer != layer or str(ent.Handle).strip() != handle
                        or current["original_color"] != originals[handle]
                        or current.get("original_rgb") != rgb.get(handle)):
                    return format_error(f"{handle} changed since selection. No highlights applied.")
            for ent, handle, _, _ in matches:
                _check_document(ctrl.acad.ActiveDocument)
                if not _com_set(ent, "Color", color):
                    raise RuntimeError(f"{handle} Color is not writable.")
                ctrl._record_write()
                if _com_get(ent, "Color") != color:
                    raise RuntimeError(f"{handle} Color readback mismatch.")
                verified += 1
        lines = [f"找到 {len(matches)} 处 '{pattern}'" if not truncated else f"仅显示前 20 处 '{pattern}'，还有其他匹配。"]
        lines.extend(f"  {h}: '{text}' (图层:{layer})" for _, h, text, layer in matches)
        fields = {"handles": [item[1] for item in matches], "truncated": truncated}
        if color:
            fields.update(original_colors=originals, highlighted=verified)
        if rgb:
            fields.update(original_rgb=rgb, restore_rgb_with="set_entity_truecolor")
        return format_success("\n".join(lines), **fields)
    except Exception as exc:
        details = f" Verified {verified} highlights. original_colors={originals} original_rgb={rgb}" if originals else ""
        return format_error(f"搜索文字失败: {exc}.{details}")


@_document_scope()
def replace_text(find: str, replace: str) -> str:
    """替换图纸中所有匹配的文字。

    Args:
        find:    要查找的文本
        replace: 替换为的文本
    """
    if not find or "\x00" in find or "\x00" in replace:
        return format_error("Provide a nonempty search string and text without embedded NULs.")
    changed, failures = [], []
    try:
        # Finish the filtered read and release the temporary selection before
        # any write can trigger a redraw. Retain only matching text objects.
        with _text_selection() as ss:
            targets = []
            for ent in ss:
                text = ent.TextString
                if find in text and find != replace:
                    targets.append((ent, text))
        for ent, original in targets:
            _check_document(ctrl.acad.ActiveDocument)
            ctrl._require_undo_owner()
            try:
                updated = original.replace(find, replace)
                if len(updated) > 256:
                    raise ValueError("TextString exceeds 256 characters.")
                if ent.TextString != original:
                    raise ValueError("Text changed since selection.")
                ent.TextString = updated
                ctrl._record_write()
                if ent.TextString != updated:
                    raise ValueError("TextString readback mismatch.")
                changed.append(str(ent.Handle))
            except Exception as exc:
                failures.append(f"{_com_get(ent, 'Handle', '?')}: {exc}")
        if failures:
            return format_error(
                f"Text replacement incomplete. Verified {len(changed)} changes, {len(failures)} failures. "
                f"Inspect before retrying. {' | '.join(failures[:5])}"
            )
        return format_success(f"已替换 {len(changed)} 处 '{find}' → '{replace}'", count=len(changed))
    except Exception as e:
        return format_error(f"替换文字失败: {e}. Verified {len(changed)} changes. Inspect before retrying.")
