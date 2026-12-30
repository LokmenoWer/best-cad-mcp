"""Resolve one feasible next action from a ranked goal and local evidence. Never dispatch tools."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable

from .cad_understanding.schema import CURRENT_SCAN_ID_SQL

# Tools whose answers depend on a current drawing snapshot. Other requests such
# as a dry-run, inspecting a selection or reading document info need no scan.
_NEEDS_SCAN = frozenset(
    """
    get_entity_statistics get_topology_summary build_drawing_ir export_drawing_ir summarize_drawing
    explain_entity find_entities_by_description
    analyze_drawing_intent detect_semantic_objects bind_all_dimensions bind_dimension_to_geometry
    extract_drawing_constraints check_drawing_constraints get_drawing_constraints propose_constraint_repair_plan
    validate_geometry get_validation_report propose_repair_plan
    """.split()
)
# Only suggest direct calls when all required arguments are known. These may
# refresh SQLite, but cannot edit a DWG or write an output file.
_NO_ARGS = frozenset(
    """
    get_document_info list_open_documents get_current_selection get_all_layers get_all_blocks get_entity_statistics
    build_drawing_ir summarize_drawing analyze_drawing_intent detect_semantic_objects bind_all_dimensions
    extract_drawing_constraints check_drawing_constraints get_drawing_constraints propose_constraint_repair_plan
    validate_geometry check_runtime_environment get_tool_help
    """.split()
)
_SELECTION = re.compile(r"\b(?:selected|selection)\b|选中|所选|已选", re.IGNORECASE)
_TARGETED_SCAN = re.compile(r"\bhandles?\b|句柄|局部刷新", re.IGNORECASE)
_RESTART = re.compile(r"\b(?:restart|rescan|from scratch)\b|重新扫描|从头|重扫", re.IGNORECASE)
_INTERRUPTED = re.compile(r"\b(?:timeout|timed out|interrupted)\b|中断|超时", re.IGNORECASE)
_NON_PLANAR = re.compile(r"三维|3d|装配|联轴器|布尔|\b(?:solid|assembly|coupling|boolean)\b", re.IGNORECASE)
_NON_GEOMETRY = re.compile(r"标注|文字|颜色|\b(?:dimensions?|annotations?|text|colou?r)\b", re.IGNORECASE)
_MAKE_FLANGE = re.compile(
    r"(?:生成|绘制|画|设计|创建|新建|做).{0,16}法兰|\b(?:draw|design|create|make|generate|build)\b.{0,48}\bflanges?\b",
    re.IGNORECASE,
)
_HOLE = re.compile(r"孔|\bholes?\b", re.IGNORECASE)
_HOLE_PARAMETER = re.compile(
    r"孔径|孔距|孔位|直径|半径|分度圆|[øφ]\s*\d|从\s*\d.{0,12}改[至到成为]\s*\d|"
    r"\b(?:diameters?|radius|radii|pitch|spacing|positions?|from\s+\d.{0,16}\bto\s+\d)",
    re.IGNORECASE,
)
_CHANGE = re.compile(r"改|调整|更新|设为|\b(?:change|modify|update|adjust|set|increase|decrease)\b", re.IGNORECASE)
_RESIZE = re.compile(r"扩孔|缩孔|扩大|放大|加大|缩小|^改孔$|\b(?:resize|enlarge|shrink|widen)\b", re.IGNORECASE)
_MOVE_PATTERN = re.compile(r"平移|移动|移位|挪动|\b(?:move|shift|relocate|reposition)\b", re.IGNORECASE)
_PATTERN = re.compile(
    r"孔阵列|孔系|安装孔|螺栓孔|\b(?:hole (?:grid|pattern)|mounting holes|bolt holes)\b", re.IGNORECASE
)


def design_intent(text: str) -> str | None:
    """Distinguish named 2D features from ordinary arrays, dimensioning and 3D work."""
    if _NON_PLANAR.search(text):
        return "other"
    if creation := _MAKE_FLANGE.search(text):
        return "other" if _NON_GEOMETRY.search(creation[0]) else "create"
    if _NON_GEOMETRY.search(text):
        return "other"
    if _HOLE.search(text) and (
        _RESIZE.search(text)
        or (_CHANGE.search(text) and _HOLE_PARAMETER.search(text))
        or (_MOVE_PATTERN.search(text) and _PATTERN.search(text))
    ):
        return "edit"
    return None


def drawing_state(scan: dict) -> str:
    if not scan:
        return "unscanned"
    if scan.get("stale"):
        return "stale"
    return "scanned" if scan.get("complete") else "partial"


def report_issue_count(db, scan: dict) -> int | None:
    """Read a single scoped scalar only when the goal needs validation evidence.

    Skip pre-migration caches. Discovery must not initialize or migrate a schema,
    deserialize large issue lists or accept a report for a replaced scan.
    """
    scan_id = scan.get("scan_id")
    if not scan_id or drawing_state(scan) != "scanned":
        return None
    scope, params = db._thread_scope_clause()
    with db._conn() as conn:
        if not db._table_exists(conn, "cad_validation_reports"):
            return None
        try:
            row = conn.execute(
                f"""SELECT issue_count FROM cad_validation_reports
                    WHERE {scope} AND scan_id = ? AND scan_id = {CURRENT_SCAN_ID_SQL}
                    ORDER BY generated_at DESC, rowid DESC LIMIT 1""",
                (*params, scan_id),
            ).fetchone()
        except sqlite3.OperationalError as error:
            if "no such column" in str(error):
                return None
            raise
    return row[0] if row and type(row[0]) is int and row[0] >= 0 else None


def _scan_arguments(scan: dict) -> dict:
    """Resume only a contiguous replacement page with the original capture options."""
    args = {"clear_db": True, "clear_annotations": False, "clear_understanding": False, "offset": 0}
    offset = scan.get("next_offset")
    options = scan.get("options")
    flags = {"derive_topology", "include_bounding_boxes", "capture_visual_geometry"}
    if (
        scan.get("mode") == "replace"
        and drawing_state(scan) == "partial"
        and scan.get("truncated") is True
        and scan.get("skipped") == 0
        and type(offset) is int
        and type(scan.get("total_available")) is int
        and 0 < offset < scan["total_available"]
        and offset == scan.get("scanned") == scan.get("saved")
        and isinstance(scan.get("scan_id"), str)
        and scan["scan_id"].strip()
        and isinstance(options, dict)
        and options.keys() == flags | {"detail_level", "topology_detail"}
        and all(isinstance(options[key], bool) for key in flags)
        and options["detail_level"] in ("minimal", "standard", "full")
        and options["topology_detail"] in ("none", "summary", "full")
    ):
        args.update(scan_id=scan["scan_id"], offset=offset, **options)
    return args


def next_route(
    candidates: list[str],
    intent: str,
    state: str,
    routes: dict,
    *,
    scan: dict | None = None,
    issue_count: Callable[[], int | None] | None = None,
    disabled: bool = False,
) -> dict:
    """Keep the requested capability separate from missing prerequisite evidence."""
    target = candidates[0] if candidates else None
    route = {"target_tool": target, "drawing_state": state, "candidates": candidates}

    def step(stage: str, tool: str | None, *missing: str, **arguments) -> dict:
        if tool and tool not in routes:
            stage, tool = "blocked", None
        return {
            **route,
            "stage": stage,
            "missing_evidence": list(missing),
            "next_action": {"tool": tool, "arguments": arguments} if tool else None,
        }

    if not target:
        return step("blocked" if disabled else "unmatched", None, "available_capability")
    if target == "get_cad_plan_run" or (target in {"execute_cad_plan", "compile_cad_workflow"}
                                        and _INTERRUPTED.search(intent)):
        return step("inspect", "get_cad_plan_run", "execution_receipt")
    if target == "execute_cad_plan" and not {"validate_cad_plan", "dry_run_cad_plan"} <= routes.keys():
        return step("blocked", None, "plan_preflight")
    if target == "scan_all_entities":
        if _SELECTION.search(intent):
            return step("inspect", "get_current_selection", "selected_handles")
        if _TARGETED_SCAN.search(intent):
            return step("prepare", "get_tool_help", "target_handles", tool_name=target)
    needs_report = target in {"propose_repair_plan", "get_validation_report"}
    if needs_report and state != "scanned" and "validate_geometry" not in routes:
        return step("blocked", None, "complete_scan", "current_validation_report")
    edit_design = target == "compile_cad_workflow" and design_intent(intent) == "edit"
    needs_scan = target in _NEEDS_SCAN or (target == "compile_cad_workflow" and (state != "new" or edit_design))
    if target == "scan_all_entities" or (needs_scan and state != "scanned"):
        resume = state == "partial" and not _RESTART.search(intent)
        arguments = _scan_arguments((scan or {}) if resume else {})
        return step("scan", "scan_all_entities", "complete_scan", **arguments)
    if needs_report:
        count = issue_count() if issue_count else None
        if count is None:
            return step("validate", "validate_geometry", "current_validation_report")
        if target == "propose_repair_plan" and count > 0:
            # An empty filter asks for proposals on all current issues. Nothing is applied.
            return step("ready", target, issue_ids=[])
        return step("inspect", "get_validation_report")
    if target in _NO_ARGS:
        return step("ready", target)
    if _SELECTION.search(intent):
        return step("inspect", "get_current_selection", "selected_handles")
    if target == "compile_cad_workflow":
        bindings = ("bindings", "binding_id") if edit_design else ()
        return step("prepare", "get_tool_help", "design_spec", *bindings, tool_name=target)
    if target == "execute_cad_plan":
        return step(
            "prepare", "get_tool_help", "validated_plan", "dry_run", "write_permission", tool_name="validate_cad_plan"
        )
    if routes[target]["read_only"]:
        return step("prepare", "get_tool_help", "arguments", tool_name=target)
    return step("prepare", "get_tool_help", "arguments", "write_permission", tool_name=target)
