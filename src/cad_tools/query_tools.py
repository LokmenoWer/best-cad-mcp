"""CAD MCP Tools — Selection sets, entity scanning, spatial queries, highlight."""
from typing import Optional, List, Dict, Any
from src.operation_result import controller_message as _controller_message
from src.cad_controller import get_controller
from src.cad_database import document_identity, get_database
from src.cad_utils import format_error, format_success
from src.document_scope import document_scope, scan_published as _scan_published
from src.operation_result import OperationText
from src.scan_state import ScanPage

ctrl = get_controller()
db = get_database()


def _sync_db_active_drawing(*, expected_drawing_id: Optional[str] = None) -> None:
    info = ctrl.get_document_info()
    name, path = document_identity(info)
    live_id = None if path else info.get("unsaved_drawing_id")
    if expected_drawing_id is not None:
        from src.cad_database import make_drawing_id
        from src.document_scope import DocumentChangedError

        # Check before activation so a rejected retry still sees the original scan.
        if expected_drawing_id != (live_id or make_drawing_id(name, path)):
            raise DocumentChangedError(
                "Active drawing differs from the scan used for existing handles. "
                "Reactivate the original drawing or rescan and review the intended targets."
            )
    db.configure_context(drawing_name=name, drawing_path=path, drawing_id=expected_drawing_id or live_id)


def _scan_entity_record(ent: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if "error" in ent:
        return None
    metadata_keys = {
        "index", "handle", "name", "type", "layer", "color", "linetype", "lineweight",
        "bbox", "bounds", "error", "properties",
    }
    geometry = {
        key: value for key, value in ent.items()
        if key not in metadata_keys
    }
    bbox = ent.get("bbox", ent.get("bounds"))
    if isinstance(bbox, (list, tuple)) and len(bbox) >= 4:
        bbox = tuple(bbox[:4])
    else:
        bbox = None
    properties = dict(ent.get("properties") or {})
    lineweight = ent.get("lineweight")
    if lineweight is not None:
        properties["lineweight"] = lineweight
        properties["lineweight_mode"] = {-1: "ByLayer", -2: "ByBlock", -3: "Default"}.get(
            lineweight, "explicit"
        )
    return {
        "handle": ent.get("handle", ""),
        "name": ent.get("name", ent.get("type", "Unknown")),
        "type": ent.get("type", "Unknown"),
        "layer": ent.get("layer", "0"),
        "color": ent.get("color", 256),
        "linetype": ent.get("linetype", "ByLayer"),
        "lineweight": lineweight,
        "properties": properties,
        "geometry": geometry,
        "bbox": bbox,
    }


def _read_scan_page(
    *, max_entities: int, clear_db: bool, clear_annotations: bool, clear_understanding: bool,
    detail_level: str, include_bounding_boxes: bool, derive_topology: bool, topology_detail: str,
    capture_visual_geometry: bool, offset: int, scan_id: Optional[str], handles: Optional[List[str]],
    require_complete: bool,
):
    if max_entities < 1 or offset < 0 or bool(offset) != bool(scan_id):
        raise ValueError("Use a positive max_entities. Continuations need both offset and scan_id.")
    if detail_level not in ("minimal", "standard", "full") or topology_detail not in ("none", "summary", "full"):
        raise ValueError("Invalid scan detail_level or topology_detail.")
    if handles is not None:
        if not handles or offset or any(not isinstance(h, str) or not h.strip() for h in handles):
            raise ValueError("Use nonempty handles without a continuation offset.")
        handles = list(dict.fromkeys(h.strip().upper() for h in handles))
        if len(handles) > max_entities:
            raise ValueError("The requested handle list exceeds max_entities.")
    mode = "handles" if handles else "replace" if clear_db else "merge"
    if clear_annotations and (offset or mode != "replace"):
        raise ValueError("clear_annotations is only valid when starting a replacement scan.")
    options = {
        "detail_level": detail_level,
        "include_bounding_boxes": include_bounding_boxes,
        "capture_visual_geometry": capture_visual_geometry,
    }
    selector = {"offset": offset} if offset else {"handles": handles} if handles else {}
    _sync_db_active_drawing()
    result = ctrl.scan_model_space(max_entities, **options, **selector)
    if not isinstance(result, dict) or result.get("success") is False or result.get("error"):
        raise RuntimeError(result.get("message") or result.get("error") if isinstance(result, dict) else "No scan data.")
    entities = result.get("entities")
    if not isinstance(entities, list) or result.get("offset", offset) != offset:
        raise ValueError("Invalid model space scan response.")
    if result.get("scanned", len(entities)) != len(entities) or len(entities) > max_entities:
        raise ValueError("Inconsistent scan page size.")
    total = result.get("total_available")
    if type(total) is not int or total < 0:
        raise ValueError("Missing or invalid model space count.")
    if "truncated" in result and result["truncated"] is not (offset + len(entities) < total):
        raise ValueError("Inconsistent model space count or truncation flag.")
    records = []
    seen = set()
    for entity in entities:
        record = _scan_entity_record(entity)
        if not record or not isinstance(record["handle"], str) or not record["handle"].strip():
            continue
        handle = record["handle"] = record["handle"].strip().upper()
        if handle in seen:
            raise ValueError("Duplicate handles in scan page.")
        seen.add(handle)
        records.append(record)
    if handles is not None and set(handles) != seen:
        details = f" {result['warning']}" if result.get("warning") else ""
        raise ValueError(f"Some requested handles could not be resolved in model space.{details}")
    if require_complete and (mode != "replace" or offset or total != len(records) or result.get("truncated")):
        details = f" {result['warning']}" if result.get("warning") else ""
        raise ValueError(f"Plan validation requires all model space entities. No partial snapshot was published.{details}")
    options.update(derive_topology=derive_topology, topology_detail=topology_detail)
    page = ScanPage(total, offset, len(entities), len(records), options, mode, scan_id)
    receipt = {}
    saved = db.upsert_entities_batch(
        records, derive_topology=derive_topology, derive_bbox=False, topology_detail=topology_detail,
        scan=page, scan_receipt=receipt, clear_annotations=clear_annotations, clear_understanding=clear_understanding,
    )
    _scan_published()
    return result, saved, len(entities) - len(records), receipt or None


@document_scope()
def scan_all_entities(clear_db: bool = True, max_entities: int = 5000,
                      clear_annotations: bool = False,
                      clear_understanding: bool = True,
                      detail_level: str = "minimal",
                      include_bounding_boxes: bool = True,
                      derive_topology: bool = True,
                      topology_detail: str = "summary",
                      capture_visual_geometry: bool = True,
                      offset: int = 0, scan_id: Optional[str] = None,
                      handles: Optional[List[str]] = None, *, require_complete: bool = False) -> str:
    """Publish one scan page atomically. Continuations and handle refreshes preserve other rows."""
    try:
        result, saved, errors, state = _read_scan_page(
            max_entities=max_entities, clear_db=clear_db, clear_annotations=clear_annotations,
            clear_understanding=clear_understanding, detail_level=detail_level,
            include_bounding_boxes=include_bounding_boxes, derive_topology=derive_topology,
            topology_detail=topology_detail, capture_visual_geometry=capture_visual_geometry,
            offset=offset, scan_id=scan_id, handles=handles, require_complete=require_complete,
        )
    except Exception as exc:
        return format_error(f"Scan failed: {exc}")
    type_stats = result.get("type_stats", {})
    lines = [f"OK: 已扫描 {saved} 个实体并保存到数据库"]
    lines.append(f"\n实体类型统计 ({len(type_stats)} 种):")
    lines.append(
        f"Scanned {result.get('scanned', saved)}/{result.get('total_available', saved)} entities "
        f"(detail_level={detail_level}, truncated={result.get('truncated', False)})."
    )
    if isinstance(state, dict):
        lines.append(
            f"scan_id={state['scan_id']} complete={state['complete']} saved={state['saved']} "
            f"skipped={state['skipped']} next_offset={state['next_offset']}"
        )
        lines.append(
            f"drawing_id={state['drawing_id']} cache_hit={state['cache_hit']} "
            f"previous_scan_id={state['previous_scan_id']} previous_entity_count={state['previous_entity_count']} "
            f"entity_count_delta={state['entity_count_delta']}"
        )
        if not state["complete"]:
            lines.append("Partial scan. Complete a replacement scan before whole-drawing validation.")
    if errors:
        lines.append(f"Skipped {errors} entities that returned scan errors.")
    if result.get("warning"):
        lines.append(f"Scan warning: {result['warning']}")
    if not derive_topology:
        lines.append("Topology derivation skipped for fast large-drawing scans.")
    elif (topology_detail or "").lower() == "summary":
        lines.append("Topology summaries were derived; use topology_detail='full' when primitive/relation topology is needed.")
    if capture_visual_geometry:
        lines.append(
            "Boundary path geometry was captured for visual grounding, including minimal scans."
        )
    if clear_annotations:
        lines.append("Model-private spatial annotations were cleared.")
    else:
        lines.append("Model-private spatial annotations were preserved.")
    if clear_understanding:
        lines.append("Cached semantic objects, constraints, validation reports, and view snapshots for this thread were cleared.")
    for t, c in sorted(type_stats.items(), key=lambda x: -x[1])[:20]:
        lines.append(f"  {t}: {c}")
    if len(type_stats) > 20:
        lines.append(f"  ... 及其他 {len(type_stats)-20} 种")
    return OperationText("\n".join(lines), scan=state,
                         **({"warning": result["warning"]} if result.get("warning") else {}))


def scan_entities_in_area(x_min: float, y_min: float,
                          x_max: float, y_max: float) -> str:
    """扫描指定矩形区域内的实体。

    Args:
        x_min, y_min: 区域左下角坐标
        x_max, y_max: 区域右上角坐标
    """
    result = ctrl.scan_entities_in_area(x_min, y_min, x_max, y_max)
    if result.get("success") is False:
        return _controller_message(result)
    entities = result.get("entities", [])
    lines = [f"在区域 [{x_min},{y_min}] → [{x_max},{y_max}] 中找到 {len(entities)} 个实体:"]
    for i, e in enumerate(entities[:30]):
        lines.append(f"  [{i}] {e['type']:<25s} Handle:{e['handle']} Layer:{e['layer']}")
    if len(entities) > 30:
        lines.append(f"  ... 及其他 {len(entities)-30} 个")
    fields = {"handles": [e["handle"] for e in entities[:30]], "count": len(entities)}
    if result.get("warning"):
        fields["warning"] = result["warning"]
        lines.append(f"  warning: {result['warning']}")
    return OperationText("\n".join(lines), **fields)


def _selection_receipt(result: dict, label: str, limit: Optional[int] = 20) -> str:
    """Expose the actual named set and distinguish a preview from its total count."""
    if result.get("success") is not True:
        return _controller_message(result)
    handles = result.get("handles", [])[:limit]
    count = result["count"]
    if result.get("selected", True):
        message = f"{label}选中 {count} 个实体"
    else:
        message = f"全图共 {count} 个实体，已返回 {len(handles)} 个句柄样本，未创建全局选择集"
    return format_success(message, ss_name=result.get("name"), count=count, handles=handles,
                          selected=result.get("selected", True), truncated=bool(result.get("truncated") or count > len(handles)),
                          **({"warning": result["warning"]} if result.get("warning") else {}))


def select_by_window(x1: float, y1: float, x2: float, y2: float) -> str:
    """窗口选择（完全在窗口内的实体被选中）。

    Args:
        x1, y1: 窗口第一个角点
        x2, y2: 窗口对角点
    """
    r = ctrl.select_by_window([x1, y1, 0], [x2, y2, 0])
    return _selection_receipt(r, "窗口")


def select_by_crossing(x1: float, y1: float, x2: float, y2: float) -> str:
    """交叉选择（与选择框相交的实体都被选中）。

    Args:
        x1, y1: 选择框第一个角点
        x2, y2: 选择框对角点
    """
    r = ctrl.select_by_crossing([x1, y1, 0], [x2, y2, 0])
    return _selection_receipt(r, "交叉窗口")


def select_all() -> str:
    """选择当前图纸中的所有实体。"""
    return _selection_receipt(ctrl.select_all(), "全图")


def get_current_selection(max_entities: int = 20,
                          detail_level: str = "standard") -> Dict[str, Any]:
    """Read the current AutoCAD PickFirst selection without changing the DWG.

    Args:
        max_entities: Maximum selected entities returned (clamped to 1..200).
        detail_level: minimal, standard, or full. Full details are previews capped
            at 256 items per variable-length field and 64 KiB total properties.

    The result reports details_truncated for previews and partial for read errors.
    """
    return ctrl.get_current_selection(
        max_entities=max_entities,
        detail_level=detail_level,
    )


def highlight_entity(handle: str, color: int = 1) -> str:
    """通过句柄高亮显示指定实体（改变其颜色）。

    Args:
        handle: 实体句柄
        color:  高亮颜色 (1=红 2=黄 3=绿 4=青 5=蓝 6=洋红)
    """
    r = ctrl.highlight_entity(handle, color)
    restore = {"original": r["original_color"]} if "original_color" in r else {}
    if r.get("original_rgb"):
        restore.update(original_rgb=r["original_rgb"], restore_with="set_entity_truecolor")
    if r["success"]:
        return format_success(f"已高亮实体 {handle}", color=color, **restore)
    return format_error(f"高亮失败: {r['message']}" + (f" {restore}" if restore else ""))


def highlight_entities(handles: List[str], color: int = 1) -> str:
    """批量高亮多个实体。

    Args:
        handles: 实体句柄列表
        color:   高亮颜色索引 (1-6)
    """
    r = ctrl.highlight_entities(handles, color)
    return _highlight_receipt(r)


def _highlight_receipt(result: dict) -> str:
    restore = {"original_colors": result.get("original_colors", {})}
    if result.get("original_rgb"):
        restore.update(original_rgb=result["original_rgb"], restore_rgb_with="set_entity_truecolor")
    if not result.get("success"):
        return format_error(f"{result.get('message', 'Highlight failed.')} {restore}")
    return format_success(result["message"], **restore)


def reset_entity_color(handle: str, original_color: int = 256) -> str:
    """重置实体颜色（恢复到高亮前的颜色）。

    Args:
        handle:         实体句柄
        original_color: 原始颜色索引
    """
    r = ctrl.reset_entity_color(handle, original_color)
    return _controller_message(r)


@document_scope()
def highlight_query_results(sql_query: str, color: int = 1) -> str:
    """执行数据库查询并用结果高亮对应实体。

    这是 AI 最强大的工具之一 — 先用 SQL 找出感兴趣的实体，
    再在 CAD 中高亮它们以供查看。

    Args:
        sql_query: 必须返回handle列的SQL查询
        color:     高亮颜色 (1-6)
    """
    try:
        _sync_db_active_drawing(expected_drawing_id=db.get_context().drawing_id)
        if db.get_scan_state().get("stale"):
            return format_error("The drawing changed since the scan. Rescan before highlighting query results.")
        result = db.execute(sql_query, read_only=True)
        rows = result.get("rows", [])
        if result.get("truncated"):
            return format_error("Query results were truncated. Narrow the query before highlighting.")
        if "handle" not in result.get("columns", []):
            return format_error("查询结果中未找到 handle 列。")
        if not rows:
            return format_success("查询未返回任何结果，未修改图纸。")

        handles = [row.get("handle") for row in rows]
        if any(not isinstance(h, str) or not h.strip() for h in handles):
            return format_error("查询结果包含无效的 handle，未修改图纸。")

        r = ctrl.highlight_entities(handles, color)
        return _highlight_receipt(r)
    except Exception as e:
        return format_error(f"查询并高亮失败: {e}")


def get_effective_entities(expand_blocks: bool = False,
                           layers: Optional[List[str]] = None,
                           exclude_blocks: Optional[List[str]] = None,
                           handles: Optional[List[str]] = None,
                           max_depth: int = 8, max_entities: int = 5000,
                           chord_tolerance: float = 0.1) -> Dict[str, Any]:
    """Return top-level or read-only recursively expanded entities with WCS paths."""
    return ctrl.get_effective_entities(
        expand_blocks=expand_blocks,
        layers=layers,
        exclude_blocks=exclude_blocks,
        handles=handles,
        max_depth=max_depth,
        max_entities=max_entities,
        chord_tolerance=chord_tolerance,
    )


def compute_effective_area(expand_blocks: bool = False,
                           layers: Optional[List[str]] = None,
                           exclude_blocks: Optional[List[str]] = None,
                           handles: Optional[List[str]] = None,
                           max_depth: int = 8, max_entities: int = 5000,
                           chord_tolerance: float = 0.1,
                           unit_to_meters: Optional[float] = None) -> Dict[str, Any]:
    """Compute raw and overlap-free WCS XY area without modifying the drawing."""
    from src.cad_block_geometry import summarize_area
    result = ctrl.get_effective_entities(
        expand_blocks=expand_blocks,
        layers=layers,
        exclude_blocks=exclude_blocks,
        handles=handles,
        max_depth=max_depth,
        max_entities=max_entities,
        chord_tolerance=chord_tolerance,
    )
    if not result.get("success", False):
        return result
    try:
        area = summarize_area(result.get("entities", []), unit_to_meters=unit_to_meters)
    except ValueError as exc:
        return {"success": False, "message": str(exc)}
    return {
        "success": True,
        "expand_blocks": expand_blocks,
        "entity_count": len(result.get("entities", [])),
        "stats": result.get("stats", {}),
        "truncated": result.get("truncated", False),
        "warnings": result.get("warnings", []) + area.pop("warnings", []),
        "errors": result.get("errors", []),
        "chord_tolerance": chord_tolerance,
        **area,
    }


def get_entity_statistics() -> str:
    """获取当前图纸的实体统计信息（从数据库）。"""
    type_stats = db.get_type_stats()
    layer_stats = db.get_layer_stats()
    total = sum(type_stats.values())

    lines = [f"图纸实体统计 (共 {total} 个)"]
    lines.append(f"\n按类型 ({len(type_stats)} 种):")
    for t, c in sorted(type_stats.items(), key=lambda x: -x[1])[:15]:
        lines.append(f"  {t}: {c}")

    lines.append(f"\n按图层 ({len(layer_stats)} 个):")
    for name, c in sorted(layer_stats.items(), key=lambda x: -x[1])[:15]:
        lines.append(f"  {name}: {c}")
    return "\n".join(lines)
