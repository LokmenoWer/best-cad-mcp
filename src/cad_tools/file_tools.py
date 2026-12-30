"""CAD MCP Tools — File I/O, export, import, purge, audit, undo/redo, commands."""
from datetime import datetime
import math
from pathlib import Path
from typing import Optional, List
from src import cad_export, image_artifacts
from src.operation_result import OperationText
from src.operation_result import controller_message as _controller_message
from src.operation_result import failure_message as _failure_message
from src.cad_controller import get_controller
from src.cad_database import document_identity, get_database
from src.cad_tools.pdf_validation import pdf_receipt
from src.cad_utils import format_success

ctrl = get_controller()
db = get_database()


def _sync_db_drawing_from_info(info, *, imported: bool = False) -> bool:
    try:
        name, path = document_identity(info)
        db.configure_context(
            drawing_name=name, drawing_path=path, select_drawing=imported,
            drawing_id=None if path else info.get("unsaved_drawing_id"),
        )
    except Exception:
        return False
    return True


def get_document_info() -> str:
    """获取当前文档的完整信息（名称、路径、统计、元数据等）。"""
    import json
    info = ctrl.get_document_info()
    _sync_db_drawing_from_info(info)
    return json.dumps(info, indent=2, ensure_ascii=False, default=str)


def export_pdf(filepath: str, paper_size: str = "",
               fit_to_extents: bool = False,
               center_plot: bool = False,
               landscape: Optional[bool] = None,
               plot_window: Optional[List[float]] = None,
               custom_scale: Optional[float] = None,
               required_text: Optional[List[str]] = None,
               strict_pdf_check: bool = False) -> str:
    """将当前图纸导出为 PDF 文件。

    Args:
        filepath: PDF 文件保存路径（如 C:/output/drawing.pdf）
    """
    r = ctrl.export_drawing(
        filepath,
        "PDF",
        paper_size=paper_size,
        fit_to_extents=fit_to_extents,
        center_plot=center_plot,
        landscape=landscape,
        plot_window=plot_window,
        custom_scale=custom_scale,
        required_text=required_text,
        strict_pdf_check=strict_pdf_check,
    )
    return pdf_receipt(r)


def import_dxf(filepath: str, allow_modify: bool = False) -> dict:
    """Import an existing DXF into a separate unsaved drawing, using native Import."""
    result = ctrl.import_dxf(filepath, allow_modify=allow_modify)
    if result.get("success"):
        _sync_db_drawing_from_info(ctrl.get_document_info(), imported=True)
    return {"ok": bool(result.get("success")), "message": result.get("message", ""), "data": result}


def export_dxf(filepath: str) -> str:
    """将当前图纸导出为 DXF 文件。

    Args:
        filepath: DXF 文件保存路径
    """
    r = ctrl.export_drawing(filepath, "DXF")
    return _controller_message(r)


def export_dwf(filepath: str) -> str:
    """将当前图纸导出为 DWF (Design Web Format) 文件。

    Args:
        filepath: DWF 文件保存路径
    """
    r = ctrl.export_drawing(filepath, "DWF")
    return _controller_message(r)


def export_image(filepath: str) -> str:
    """将当前视图导出为图片 (BMP/WMF)。

    Args:
        filepath: 图片保存路径（.bmp 或 .wmf）
    """
    ext = Path(filepath).suffix.lower()
    if ext not in {"", ".bmp", ".wmf"}:
        return "ERROR: export_image requires a .bmp or .wmf filename."
    ext = ext.lstrip(".").upper() or "BMP"
    try:
        target = cad_export.output_path(filepath, ext)
    except (OSError, ValueError) as exc:
        return f"ERROR: {exc}"
    r = ctrl.export_drawing(str(target), ext)
    if not isinstance(r, dict) or r.get("success", r.get("ok")) is not True:
        message = (r.get("message") or r.get("error")) if isinstance(r, dict) else ""
        return OperationText(message or "ERROR: Image export was not confirmed.", ok=False)
    return _controller_message(r)


def export_view_image(filepath: Optional[str] = None,
                      zoom_extents_first: bool = False) -> str:
    """Export the current AutoCAD view for vision-capable model inspection.

    This model-facing verification helper writes a review artifact to disk and
    does not add visible geometry, layers, XData, or marks to the DWG. WMF is
    the reliable AutoCAD COM image export format in this server.
    """
    if filepath is None or not str(filepath).strip():
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        filepath = f"cad_view_{stamp}.wmf"

    suffix = Path(filepath).suffix.lower()
    if suffix not in {".wmf", ".bmp"}:
        return (
            "ERROR: AutoCAD COM image export in this MCP supports WMF reliably "
            "and BMP via Windows GDI+. "
            "Use a .wmf filepath, or export_pdf and render the PDF externally "
            "if a raster PNG/JPG is required."
        )

    try:
        filepath = str(image_artifacts.output_path(filepath))
    except (OSError, ValueError) as exc:
        return f"ERROR: {exc}"
    if zoom_extents_first:
        try:
            # The WMF/BMP export already regenerates all viewports and waits
            # for the graphics update before collecting model-space entities.
            error = _failure_message(ctrl.zoom_extents())
            if error:
                return f"ERROR: Could not prepare the view: {error}"
        except Exception as exc:
            return f"ERROR: Could not prepare the view: {exc}"

    message = export_image(filepath)
    if _failure_message(message):
        return message
    return OperationText(
        f"{message}\n"
        f"Visual verification artifact: {filepath}\n"
        "This export is model-only review output and does not modify the DWG."
    )


def purge_drawing() -> str:
    """清理图纸中未使用的对象（图层、线型、块、文字样式等）。"""
    r = ctrl.purge_all()
    return _controller_message(r)


def audit_drawing() -> str:
    """审计并修复当前图纸中的错误。"""
    r = ctrl.audit()
    return _controller_message(r)


def undo(count: int = 1) -> str:
    """撤销上一步操作。

    Args:
        count: 撤销步数（默认1）
    """
    r = ctrl.undo(min(count, 100))
    return _controller_message(r)


def begin_undo_group(name: str = "MCP") -> dict:
    """Begin an AutoCAD undo group for transactional tool batches."""
    r = ctrl.begin_undo_group(name)
    return {"ok": bool(r.get("success")), **r}


def end_undo_group(name: str = "MCP") -> dict:
    """End an AutoCAD undo group."""
    r = ctrl.end_undo_group(name)
    return {"ok": bool(r.get("success")), **r}


def rollback_undo_group(name: str = "MCP") -> dict:
    """Rollback an AutoCAD undo group when supported."""
    r = ctrl.rollback_undo_group(name)
    return {"ok": bool(r.get("success")), **r}


def redo(count: int = 1) -> str:
    """重做上一步撤销的操作。

    Args:
        count: 重做步数（默认1）
    """
    r = ctrl.redo(min(count, 100))
    return _controller_message(r)


def regen(which: str = "all") -> str:
    """重新生成图形显示。

    Args:
        which: "all"=所有视口, "active"=仅活动视口
    """
    r = ctrl.regen(which)
    return _controller_message(r)


def send_command(command: str) -> str:
    """向 AutoCAD 命令行发送原始命令（高级用户/谨慎使用）。

    这允许执行任何 AutoCAD 命令，用于 MCP 工具未覆盖的功能。

    Args:
        command: AutoCAD 命令字符串（如 "LINE 0,0 10,10 "）
    """
    r = ctrl.send_command(command)
    return _controller_message(r)


def get_variable(variable_name: str) -> str:
    """获取 AutoCAD 系统变量的值。

    Args:
        variable_name: 系统变量名称（如 INSUNITS, LTSCALE, DIMSCALE...）
    """
    val = ctrl.get_variable(variable_name)
    if isinstance(val, dict):
        return _controller_message(val)
    return f"{variable_name} = {val}"


def set_variable(variable_name: str, value: str) -> str:
    """设置 AutoCAD 系统变量的值。

    Args:
        variable_name: 系统变量名称（如 LTSCALE, DIMSCALE, FILLETRAD）
        value:         要设置的值（支持数字和字符串）
    """
    # Only GetVariable can distinguish a layer named "01" from a numeric value.
    return _controller_message(ctrl.set_variable(variable_name, value))


def measure_distance(x1: float, y1: float, x2: float, y2: float,
                     z1: float = 0.0, z2: float = 0.0) -> str:
    """计算两点之间的直线距离。

    Args:
        x1, y1, z1: 第一个点坐标
        x2, y2, z2: 第二个点坐标
    """
    dist = ctrl.get_distance([x1, y1, z1], [x2, y2, z2])
    dx, dy = x2 - x1, y2 - y1
    angle = math.atan2(dy, dx) * 180.0 / math.pi
    return (f"距离: {dist:.4f} 单位\n"
            f"X增量: {dx:.4f}\nY增量: {dy:.4f}\n角度: {angle:.2f}°")


def create_snapshot(name: str = "") -> str:
    """创建当前图纸状态快照（保存到数据库，用于前后对比）。

    Args:
        name: 快照名称（可选，默认使用图纸名）
    """
    info = ctrl.get_document_info()
    if not _sync_db_drawing_from_info(info):
        reason = info.get("error") or info.get("message") if isinstance(info, dict) else None
        return f"创建快照失败: {reason or '无法确定当前图纸'}"

    # Scan current state
    scan = ctrl.scan_model_space(500)

    snapshot_id = db.create_snapshot(
        drawing_name=name or info.get("name", "unknown"),
        entity_count=info.get("entity_count", 0),
        layer_count=info.get("layers_count", 0),
        block_count=info.get("blocks_count", 0),
        type_stats=scan.get("type_stats", {}),
        snapshot_data={
            "document_info": info,
            "entity_count": len(scan.get("entities", [])),
        },
    )
    return format_success(f"已创建快照 #{snapshot_id}",
                          entity_count=scan.get("total", 0),
                          types=len(scan.get("type_stats", {})))


def get_snapshots(limit: int = 5) -> str:
    """列出最近的图纸快照。

    Args:
        limit: 返回的快照数量
    """
    snapshots = db.get_recent_snapshots(limit)
    if not snapshots:
        return "无快照记录"
    lines = [f"最近 {len(snapshots)} 个快照:"]
    for s in snapshots:
        lines.append(
            f"  #{s['id']} {s['drawing_name']} "
            f"实体:{s['entity_count']} 图层:{s['layer_count']} "
            f"时间:{s['created_at']}")
    return "\n".join(lines)
