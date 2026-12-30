"""CAD MCP Tools — Database query, groups, styles, and utilities."""
from typing import Optional, List, Dict, Any
import importlib.metadata
import importlib.util
import math
import json
import os
from pathlib import Path
import platform
import shutil
import sys
import threading
from packaging.specifiers import SpecifierSet
from packaging.version import InvalidVersion, Version
from src.tool_routing import ToolRouter as _ToolRouter
from src.operation_result import OperationText, controller_message as _controller_message
from src.route_state import drawing_state as _drawing_state, report_issue_count as _report_issue_count
from src.cad_controller import get_controller
from src.cad_tools.query_tools import _selection_receipt
from src.cad_database import get_database
from src.cad_utils import format_error, format_success
from src.cad_understanding.result import ToolResult, error_result, ok_result

ctrl = get_controller()
db = get_database()


# ── Database Query Tools ───────────────────────────────────────

def get_all_tables() -> str:
    """获取数据库中的所有表名。"""
    tables = db.get_tables()
    tables.sort()
    return f"数据库表 ({len(tables)} 个):\n" + "\n".join(f"  - {t}" for t in tables)


def get_table_schema(table_name: str) -> str:
    """获取指定表的列结构。

    Args:
        table_name: 表名
    """
    columns = db.get_table_schema(table_name)
    return json.dumps(columns, indent=2, ensure_ascii=False)


def execute_query(query: str,
                  max_rows: int = 1000,
                  timeout_ms: int = 5000,
                  max_result_bytes: int = 1_000_000) -> str:
    """在 CAD 元数据数据库上执行 SQL 查询。

    数据库包含扫描后的实体、图层、图块、文本模式等信息。
    这是 AI 理解图纸的关键工具 — 可以用只读 SQL 进行复杂的过滤、统计、关联分析。

    常用表:
      - cad_entities:  所有扫描的实体（handle, type, layer, color, properties JSON）
      - cad_geometry_primitives: 派生点、线、曲线、面、体
      - cad_geometry_relations:  派生拓扑关系（starts_at/ends_at/bounded_by）
      - cad_topology_summary:    每个实体的点线面体摘要
      - cad_layers:    图层配置
      - cad_blocks:    图块定义
      - text_patterns: 文本搜索统计
      - drawing_snapshots: 图纸快照

    常用查询示例:
      - 按类型统计: SELECT type, COUNT(*) FROM cad_entities GROUP BY type
      - 按图层过滤: SELECT * FROM cad_entities WHERE layer='WALL'
      - 搜索文字:   SELECT * FROM cad_entities WHERE json_extract(geometry, '$.text_string') LIKE '%门%'

    Args:
        query: 只读 SQL 查询字符串（SELECT/WITH/PRAGMA/EXPLAIN）
        max_rows: 最多返回行数（硬上限由服务端控制）
        timeout_ms: 查询执行超时窗口
        max_result_bytes: 返回 JSON 的近似字节上限
    """
    try:
        result = db.execute(
            query,
            read_only=True,
            max_rows=max_rows,
            timeout_ms=timeout_ms,
            max_result_bytes=max_result_bytes,
        )
        if "columns" in result:
            # Return as formatted table
            cols = result["columns"]
            rows = result["rows"]
            suffix = ""
            if result.get("truncated"):
                limits = result.get("limits", {})
                suffix = (
                    "\n\nTRUNCATED: result was limited by "
                    f"max_rows={limits.get('max_rows')}, "
                    f"timeout_ms={limits.get('timeout_ms')}, "
                    f"max_result_bytes={limits.get('max_result_bytes')}."
                )
            if not rows:
                return f"查询返回 0 行 (列: {', '.join(cols)}){suffix}"
            return json.dumps(rows, indent=2, ensure_ascii=False, default=str) + suffix
        else:
            return f"已执行，影响 {result['affected_rows']} 行"
    except Exception as e:
        return f"查询执行失败: {e}"


def execute_sql_query(query: str,
                      max_rows: int = 1000,
                      timeout_ms: int = 5000,
                      max_result_bytes: int = 1_000_000) -> str:
    """已废弃：请使用 execute_query。此函数只保留为兼容别名。"""
    return execute_query(
        query,
        max_rows=max_rows,
        timeout_ms=timeout_ms,
        max_result_bytes=max_result_bytes,
    )


def get_workspace_context() -> str:
    """Return the active workspace/conversation/thread/drawing database scope."""
    return json.dumps(db.get_context_dict(), indent=2, ensure_ascii=False)


def get_database_maintenance_status() -> str:
    """Return SQLite maintenance and runtime-artifact status."""
    return json.dumps(db.get_maintenance_status(), indent=2, ensure_ascii=False, default=str)


def maintain_database(max_view_snapshots_per_scope: int = 20,
                      max_validation_reports_per_scope: int = 20,
                      incremental_vacuum_pages: int = 1000,
                      vacuum: bool = False) -> str:
    """Prune cache tables and reclaim SQLite free pages."""
    result = db.maintain(
        max_view_snapshots_per_scope=max_view_snapshots_per_scope,
        max_validation_reports_per_scope=max_validation_reports_per_scope,
        incremental_vacuum_pages=incremental_vacuum_pages,
        vacuum=vacuum,
    )
    return json.dumps(result, indent=2, ensure_ascii=False, default=str)


def clear_understanding_cache() -> str:
    """Clear semantic/constraint/validation/view caches for the active thread."""
    result = db.clear_understanding_cache()
    return json.dumps(result, indent=2, ensure_ascii=False, default=str)


def get_legacy_database_status() -> str:
    """Report whether the retired root-level autocad_data.db is present."""
    return json.dumps(db.get_legacy_database_status(), indent=2, ensure_ascii=False, default=str)


def set_workspace_context(workspace_root: Optional[str] = None,
                          workspace_id: Optional[str] = None,
                          conversation_id: Optional[str] = None,
                          thread_id: Optional[str] = None,
                          drawing_id: Optional[str] = None,
                          drawing_name: Optional[str] = None,
                          drawing_path: Optional[str] = None) -> str:
    """Set the database scope used by subsequent CAD metadata operations."""
    context = db.configure_context(
        workspace_root=workspace_root,
        workspace_id=workspace_id,
        conversation_id=conversation_id,
        thread_id=thread_id,
        drawing_id=drawing_id,
        drawing_name=drawing_name,
        drawing_path=drawing_path,
    )
    return json.dumps(context, indent=2, ensure_ascii=False)


def activate_workspace_drawing(drawing_name: str = "active",
                               drawing_path: str = "",
                               drawing_id: Optional[str] = None) -> str:
    """Switch the metadata scope to a drawing inside the current workspace."""
    context = db.activate_drawing(
        name=drawing_name,
        path=drawing_path,
        drawing_id=drawing_id,
    )
    return json.dumps(context, indent=2, ensure_ascii=False)


def list_workspace_drawings(limit: int = 100) -> str:
    """List drawings known to the current workspace metadata database."""
    rows = db.list_workspace_drawings(limit)
    return json.dumps(rows, indent=2, ensure_ascii=False, default=str)


def _preflight_check(name: str,
                     ok: bool,
                     required: bool,
                     detail: str,
                     remediation: str = "") -> Dict[str, Any]:
    return {
        "name": name,
        "ok": bool(ok),
        "required": bool(required),
        "detail": str(detail),
        "remediation": str(remediation or ""),
    }


def _module_available(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except Exception:
        return False


def _distribution_version(distribution_name: str) -> str:
    try:
        return importlib.metadata.version(distribution_name)
    except (importlib.metadata.PackageNotFoundError, ValueError):
        return ""
    except Exception:
        return ""


_MCP_SDK_SPECIFIER = SpecifierSet(">=2.0.0,<3.0.0")


def _mcp_sdk_version_supported(version: str) -> bool:
    try:
        return Version(version) in _MCP_SDK_SPECIFIER
    except InvalidVersion:
        return False
    except Exception:
        return False


def _first_existing_path(paths: List[str]) -> str:
    for path in paths:
        if Path(path).exists():
            return path
    return ""


def check_runtime_environment(check_autocad: bool = False,
                              require_visual_export: bool = False) -> ToolResult:
    """Run a read-only runtime preflight before CAD work.

    Args:
        check_autocad: Also try to connect to a live AutoCAD COM instance.
        require_visual_export: Treat missing raster/SVG render helpers as a
            blocking issue instead of a warning.
    """
    checks: List[Dict[str, Any]] = []
    checks.append(_preflight_check(
        "windows_host",
        platform.system().lower() == "windows",
        True,
        f"platform={platform.platform()}",
        "Run best-cad-mcp on Windows because AutoCAD COM is Windows-only.",
    ))
    checks.append(_preflight_check(
        "python_version",
        sys.version_info >= (3, 11),
        True,
        f"python={sys.version.split()[0]} executable={sys.executable}",
        "Use Python 3.11 or newer.",
    ))

    python_shim = "WindowsApps" in sys.executable
    checks.append(_preflight_check(
        "python_executable",
        not python_shim,
        False,
        sys.executable,
        "Point the MCP client at the project .venv/Scripts/python.exe or installed cad-mcp command.",
    ))

    for module_name in ["mcp", "win32com.client", "pythoncom", "comtypes", "pyautocad"]:
        checks.append(_preflight_check(
            f"python_module:{module_name}",
            _module_available(module_name),
            True,
            module_name,
            "Install with `python -m pip install -r requirements.txt && python -m pip install -e .`.",
        ))

    mcp_version = _distribution_version("mcp")
    checks.append(_preflight_check(
        "mcp_sdk_version",
        _mcp_sdk_version_supported(mcp_version),
        True,
        f"mcp={mcp_version or 'not installed'}; required >=2.0.0,<3.0.0",
        "Install or upgrade best-cad-mcp in the Python environment used by the "
        "MCP client, then restart the client. For a source checkout, run "
        "`python -m pip install --upgrade -e .`.",
    ))

    workspace = Path(os.environ.get("CAD_MCP_WORKSPACE_ROOT") or os.getcwd())
    checks.append(_preflight_check(
        "workspace_root",
        workspace.exists() and os.access(str(workspace), os.W_OK),
        True,
        str(workspace),
        "Start the MCP server from a writable workspace or set CAD_MCP_WORKSPACE_ROOT.",
    ))
    legacy_status = db.get_legacy_database_status()
    checks.append(_preflight_check(
        "legacy_root_database",
        not (legacy_status["exists"] and not legacy_status["is_active_db"]),
        False,
        legacy_status["recommendation"] or "no retired autocad_data.db detected",
        "Archive or delete the root-level autocad_data.db after confirming old data is no longer needed.",
    ))

    autocad_required = bool(check_autocad)
    connection_help = "Start and license AutoCAD under this Windows user, then retry."
    progid = None
    if check_autocad:
        try:
            autocad_ok = bool(ctrl.connect(visible=False))
            detail = "connected" if autocad_ok else "AutoCAD COM connection failed"
            if autocad_ok:
                progid = ctrl.last_attach_progid
            if not autocad_ok and (getattr(ctrl, "last_com_error", None) or {}).get("category") == "temporarily_busy":
                detail = "AutoCAD is running but busy or waiting for input"
                connection_help = "Finish the current command or dialog in AutoCAD and check is_autocad_idle."
        except Exception as exc:
            autocad_ok = False
            detail = f"{type(exc).__name__}: {exc}"
    else:
        autocad_ok = True
        detail = "skipped; pass check_autocad=True before live drawing/editing"
    live = _preflight_check(
        "autocad_com_live",
        autocad_ok,
        autocad_required,
        detail,
        connection_help,
    )
    if progid:
        requested = os.environ.get("CAD_MCP_AUTOCAD_PROGID", "").strip()
        fallback = bool(requested) and requested.casefold() != progid.casefold()
        live.update(progid=progid, progid_fallback=fallback)
        live["detail"] += f" via {progid}"
        if fallback:
            live["detail"] += " (fallback from CAD_MCP_AUTOCAD_PROGID)"
    checks.append(live)

    python_visual_renderer = ""
    if _module_available("cairosvg") and _module_available("PIL"):
        python_visual_renderer = "python:cairosvg+Pillow"
    elif _module_available("cairosvg"):
        python_visual_renderer = "python:cairosvg"

    converter = (
        shutil.which("magick")
        or shutil.which("inkscape")
        or shutil.which("rsvg-convert")
        or python_visual_renderer
        or _first_existing_path([
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        ])
    )
    checks.append(_preflight_check(
        "visual_review_renderer",
        bool(converter),
        bool(require_visual_export),
        converter or "not found",
        "Install ImageMagick/Inkscape/librsvg, or make Chrome/Edge available for SVG/PDF visual review.",
    ))

    blockers = [check for check in checks if check["required"] and not check["ok"]]
    warnings = [
        f"{check['name']}: {check['detail']}"
        for check in checks
        if not check["required"] and not check["ok"]
    ]
    data = {
        "ready": not blockers,
        "checks": checks,
        "policy": {
            "before_live_cad_work": [
                "check_runtime_environment(check_autocad=True)",
                "create_new_drawing or open_drawing",
                "scan_all_entities before editing existing drawings",
            ],
            "before_multi_step_modify": [
                "validate_cad_plan",
                "dry_run_cad_plan",
                "execute_cad_plan only with allow_modify=True",
            ],
            "after_modify": [
                "scan_all_entities",
                "validate_geometry",
                "export_view_image_with_mapping when visual evidence matters",
            ],
        },
    }
    if blockers:
        return error_result(
            "Runtime preflight failed; required CAD environment checks are not satisfied.",
            data={**data, "blockers": blockers},
            warnings=warnings,
            next_tools=["check_runtime_environment"],
        )
    return ok_result(
        "Runtime preflight passed.",
        data=data,
        warnings=warnings,
        next_tools=["create_new_drawing", "open_drawing", "recommend_cad_tools"],
    )


def get_entity_topology(handle: str) -> str:
    """Return derived point/line/surface topology for one entity."""
    topology = db.get_entity_topology(handle)
    return json.dumps(topology, indent=2, ensure_ascii=False, default=str)


def get_topology_summary(limit: int = 100) -> str:
    """Return compact topology summaries for scanned entities."""
    rows = db.get_topology_summary(limit)
    return json.dumps(rows, indent=2, ensure_ascii=False, default=str)


def add_spatial_annotation(label: str, target_kind: str = "entity",
                           handle: Optional[str] = None,
                           primitive_key: Optional[str] = None,
                           description: str = "",
                           point: Optional[List[float]] = None,
                           point2: Optional[List[float]] = None,
                           bbox: Optional[List[float]] = None,
                           confidence: float = 1.0,
                           properties: Optional[Dict[str, Any]] = None,
                           annotation_id: Optional[str] = None,
                           source: str = "model") -> str:
    """Store a hidden model-only spatial label in SQLite, not in the DWG."""
    try:
        row = db.upsert_spatial_annotation(
            annotation_id=annotation_id,
            label=label,
            target_kind=target_kind,
            description=description,
            entity_handle=handle,
            primitive_key=primitive_key,
            point=point,
            point2=point2,
            bbox=bbox,
            confidence=confidence,
            source=source,
            properties=properties,
        )
        return (
            "OK: stored model-private spatial annotation. "
            "No AutoCAD geometry, layers, XData, or dictionaries were modified.\n"
            + json.dumps(row, indent=2, ensure_ascii=False, default=str)
        )
    except Exception as e:
        return f"ERROR: add_spatial_annotation failed: {e}"


def list_spatial_annotations(annotation_id: Optional[str] = None,
                             label: Optional[str] = None,
                             target_kind: Optional[str] = None,
                             handle: Optional[str] = None,
                             limit: int = 100, include_validity: bool = False) -> str:
    """List hidden model-only spatial labels from the MCP SQLite database."""
    rows = db.list_spatial_annotations(
        annotation_id=annotation_id,
        label=label,
        target_kind=target_kind,
        entity_handle=handle,
        limit=limit,
        include_validity=include_validity,
    )
    return json.dumps(rows, indent=2, ensure_ascii=False, default=str)


def clear_spatial_annotations(annotation_id: Optional[str] = None,
                              label: Optional[str] = None,
                              target_kind: Optional[str] = None,
                              handle: Optional[str] = None) -> str:
    """Delete hidden model-only spatial labels from SQLite only."""
    count = db.delete_spatial_annotations(
        annotation_id=annotation_id,
        label=label,
        target_kind=target_kind,
        entity_handle=handle,
    )
    return (
        f"OK: removed {count} model-private spatial annotation(s). "
        "The DWG was not modified."
    )


# ── Group Tools ────────────────────────────────────────────────

def create_group(name: str, handles: List[str]) -> str:
    """创建实体组（将多个实体编组为一个可选择的组）。

    Args:
        name:    组名称
        handles: 要包含的实体句柄列表
    """
    r = ctrl.create_group(name, handles)
    return _controller_message(r)


def get_all_groups() -> str:
    """列出所有已创建的实体组。"""
    groups = ctrl.get_all_groups()
    if isinstance(groups, dict):
        return _controller_message(groups)
    if not groups:
        return "无实体组"
    lines = [f"共 {len(groups)} 个组:"]
    for i, g in enumerate(groups):
        lines.append(f"  [{i}] {g['name']:<20s} 实体数: {g['count']}")
    return "\n".join(lines)


# ── Hatch Tools ────────────────────────────────────────────────

def add_hatch(pattern_name: str = "ANSI31",
              associativity: bool = True,
              layer: Optional[str] = None,
              color: str = "bylayer",
              boundary_handles: Optional[List[str]] = None) -> str:
    """按闭合边界创建填充。省略边界时只暂存参数，等待 hatch_add_boundary 提交。

    Args:
        pattern_name: 填充图案名称 (ANSI31=斜线, ANSI32=交叉斜线,
                      SOLID=实心, AR-CONC=混凝土, AR-SAND=沙土,
                      EARTH=泥土, GRASS=草地, etc.)
        associativity: 是否关联（边界改变时填充自动更新）
        layer:   图层名称
        color:   颜色
        boundary_handles: 同一图形中组成一个闭合外环的实体句柄
    """
    pattern_map = {
        "斜线": "ANSI31", "交叉斜线": "ANSI32", "实心": "SOLID",
        "混凝土": "AR-CONC", "砖": "AR-BRSTD", "沙土": "AR-SAND",
        "泥土": "EARTH", "草地": "GRASS", "网格": "NET",
        "点": "DOTS", "蜂窝": "HONEY",
    }
    actual_pattern = pattern_map.get(pattern_name.strip(), pattern_name.strip())
    try:
        # acHatchPatternTypePreDefined = 1 for ANSI31, SOLID and other named patterns.
        result = ctrl.add_hatch(1, actual_pattern, associativity, boundary_handles=boundary_handles,
                                layer=layer, color=color)
        if not result.get("success"):
            return _controller_message(result)
        if pending := result.get("pending_hatch_id"):
            return format_success(
                "已暂存填充参数，尚未修改图纸。Pending hatch only. No DWG entity has been created.",
                pending_hatch_id=pending, pattern=actual_pattern, created=False,
                note="Call hatch_add_boundary(handle=pending_hatch_id, boundary_handles=[...]) in the same drawing "
                     "within 30 minutes. Use the native handle returned by that call for subsequent edits.",
            )
        return format_success("已创建闭合填充", handle=result["handle"], pattern=actual_pattern,
                              count=result["count"], loop_count=result["loop_count"])
    except Exception as exc:
        return format_error(f"创建填充失败: {exc}")


# ── Additional Utility Functions ────────────────────────────────

def angle_to_real(angle_str: str, unit: int = 0) -> str:
    """Parse angle string to radians.

    Args:
        angle_str: angle string (e.g., "45.5", "45d30'0\"")
        unit: 0=degrees, 1=deg/min/sec, 2=grads, 3=radians
    """
    rad = ctrl.angle_to_real(angle_str, unit)
    if isinstance(rad, dict):
        return _controller_message(rad)
    deg = rad * 180.0 / 3.141592653589793
    return f"输入: {angle_str} → {rad:.6f} 弧度 ({deg:.4f}°)"


def angle_to_string(angle_rad: float, unit: int = 0, precision: int = 2) -> str:
    """Format radian angle to string in specified unit.

    Args:
        angle_rad: angle in radians
        unit: 0=decimal degrees, 1=deg/min/sec, 2=grads, 3=radians
        precision: number of decimal places
    """
    s = ctrl.angle_to_string(angle_rad, unit, precision)
    if isinstance(s, dict):
        return _controller_message(s)
    return f"{angle_rad:.6f} rad → {s}"


def distance_to_real(dist_str: str, unit: int = 0) -> str:
    """Parse distance string to real value.

    Args:
        dist_str: distance string
        unit: 0=decimal, 1=engineering, 2=architectural, 3=fractional
    """
    val = ctrl.distance_to_real(dist_str, unit)
    if isinstance(val, dict):
        return _controller_message(val)
    return f"输入: {dist_str} → {val:.6f}"


def real_to_string(value: float, unit: int = 0, precision: int = 2) -> str:
    """Format real value to string in specified unit format.

    Args:
        value: numeric value
        unit: 0=decimal, 1=engineering, 2=architectural, 3=fractional
        precision: decimal precision
    """
    s = ctrl.real_to_string(value, unit, precision)
    if isinstance(s, dict):
        return _controller_message(s)
    return f"{value:.6f} → {s}"


def select_on_screen() -> str:
    """Prompt user to select entities interactively on screen."""
    return _selection_receipt(ctrl.select_on_screen(), "屏幕")


def delete_selection_set(ss_name: str = "MCP_TEMP_SS") -> str:
    """Delete a selection set while preserving all drawing entities.

    Args:
        ss_name: selection set name
    """
    r = ctrl.selection_delete(ss_name)
    return _controller_message(r)


def erase_selection_entities(ss_name: str = "MCP_TEMP_SS") -> str:
    """Erase all drawing entities in a selection set.

    Args:
        ss_name: selection set name
    """
    return _controller_message(ctrl.selection_erase(ss_name))


def clear_selection_set(ss_name: str = "MCP_TEMP_SS") -> str:
    """Clear a selection set (remove entities from set, not from drawing).

    Args:
        ss_name: selection set name
    """
    r = ctrl.selection_clear(ss_name)
    return _controller_message(r)


def _schedule_process_exit(delay_seconds: float, exit_code: int) -> None:
    def delayed_exit():
        import time
        time.sleep(delay_seconds)
        os._exit(exit_code)

    thread = threading.Thread(target=delayed_exit, daemon=True)
    thread.start()


def restart_mcp(delay_seconds: float = 0.5, exit_code: int = 0) -> str:
    """Request a soft MCP restart after this tool response is returned."""
    if not math.isfinite(delay_seconds) or not -(2**31) <= exit_code < 2**31:
        return OperationText("Invalid restart delay or exit code.", ok=False)
    delay = min(max(float(delay_seconds), 0.1), 60.0)
    _schedule_process_exit(delay, int(exit_code))
    return (
        f"MCP restart requested. This process will exit in {delay}s so the MCP "
        "host can start a fresh process with the latest code."
    )


# ── Help / Documentation ───────────────────────────────────────

# The server populates this index from successful MCP registrations.
_router = _ToolRouter()
TOOL_ROUTING_CATALOG = _router.routes.values()


def recommend_cad_tools(intent: str, max_results: int = 8, drawing_state: str = "auto") -> OperationText:
    """Rank the requested tools and suggest one evidence-driven next action without calling AutoCAD."""
    scan = db.get_scan_state() if drawing_state in ("auto", "partial", "scanned") else {}
    if drawing_state == "auto":
        drawing_state = _drawing_state(scan)
    return _router.recommend(
        intent, max_results, drawing_state, scan=scan, issue_count=lambda: _report_issue_count(db, scan),
    )


def plan_operation_help(name: str) -> OperationText:
    """Expose one nested CADPlan contract on demand, independently of top-level profile size."""
    from src.cad_understanding.plan_contract import (
        HANDLE_LIST_ARGS, MULTI_OUTPUT_OPS, NO_OUTPUT_OPS, POSTCONDITIONS, SAFE_PLAN_OPS, argument_model,
    )

    plan_tools = {"validate_cad_plan", "dry_run_cad_plan", "execute_cad_plan"}
    excluded = set(os.environ.get("CAD_MCP_TOOLS_EXCLUDE", "").replace(",", " ").split())
    if (
        not isinstance(name, str) or name not in SAFE_PLAN_OPS or name in excluded
        or not (plan_tools - excluded).intersection(_router.routes)
    ):
        return format_error("Unknown or unavailable CADPlan operation.")

    schema = argument_model(name).model_json_schema()
    props = schema["properties"]
    inputs = {
        key: "many" if key in HANDLE_LIST_ARGS else "one"
        for key in props if key in HANDLE_LIST_ARGS or key in {"handle", "table_handle"}
    }
    output = "none" if name in NO_OUTPUT_OPS else "many" if name in MULTI_OUTPUT_OPS else "one"
    hints = [
        "This is a nested CADPlan operation. Its top-level tool may be hidden by the profile.",
        "Use plan preconditions and step or plan postconditions with type, target, value and optional tolerance.",
        "Only exists accepts a target list. Omit its value or use true. Tolerances must be finite and nonnegative.",
        "Use [x,y] or [x,y,z] for center, start_point and end_point. A circle value needs center, positive radius and layer.",
        "Each plan preserve entry needs a native target handle, a nonempty properties list and optional tolerance.",
    ]
    if output == "none":
        hints.append("Omit save_as. This operation has no output handle.")
    elif output == "many":
        hints.append("save_as binds a handle list even for one output. Refer to it later with $name.")
    else:
        hints.append("save_as binds a single output handle. Refer to it later with $name.")
    if any(value == "many" for value in inputs.values()):
        hints.append("Pass a list of handles or a $variable containing a handle or handle list.")
    if "radius" in props:
        hints.append("Use a positive radius.")
    if name == "draw_line":
        hints.append("Use distinct endpoints with start_x, start_y, end_x and end_y fields.")
    references = {
        "draw_line": "start and end points",
        "draw_circle": "a center point and a radius length",
        "move_entity": "an entity handle, from_point and to_point",
        "add_linear_dimension": "first and second picks with an XY axis and a signed nonzero offset",
    }
    if name in references:
        hints.append(f"Optional step ref_args can supply {references[name]} using plan geometry_refs. "
                     "Omit the corresponding literal coordinates. Preview and retain data.reviewed_plan.")
    if name in ("draw_line", "draw_circle", "scale_entity", "add_linear_dimension"):
        hints.append('Use {"param":"name"} in a supported numeric slot with plan parameters or derived.')
    if name == "add_hatch":
        hints.append("Pass boundary_handles for one closed outer loop. The saved result is a native hatch handle.")
    contract = {
        "op": name,
        "input_schema": schema,
        "handle_inputs": inputs,
        "output_cardinality": output,
        "save_as_allowed": output != "none",
        "condition_locations": ["preconditions", "steps[].postconditions", "postconditions"],
        "postconditions": sorted(POSTCONDITIONS),
        "preserve_properties": sorted(POSTCONDITIONS - {"exists"}),
        "hints": hints,
    }
    lines = [
        f"CADPlan operation: {name}",
        f"Required arguments: {', '.join(schema.get('required', [])) or 'none'}",
        f"Optional arguments: {', '.join(key for key in props if key not in schema.get('required', [])) or 'none'}",
        f"Handle inputs: {', '.join(f'{key} ({kind})' for key, kind in inputs.items()) or 'none'}",
        f"Output handles: {output}",
        f"Condition types: {', '.join(contract['postconditions'])}",
        *hints,
    ]
    return OperationText("\n".join(lines), plan_operation=contract)


def get_tool_help(tool_name: Optional[str] = None) -> str:
    """Describe registered tools from the same catalog used for recommendations."""
    return _router.help(tool_name)
