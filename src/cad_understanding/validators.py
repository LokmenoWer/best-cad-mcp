"""Geometry validation reports for scanned CAD metadata."""

from __future__ import annotations

import json
import math
from fractions import Fraction
from typing import Any, Dict, List, Optional, Tuple

from src.cad_database import (
    CADDatabase,
    drawing_file_fingerprint,
    make_drawing_id,
    normalize_drawing_path,
)

from .annotation_boxes import annotation_crossings, valid_box
from .common import (
    all_blocks,
    all_entities,
    bbox_dict,
    bbox_from_row,
    bbox_intersects,
    current_scope,
    decode_json,
    ensure_understanding_schema,
    entity_geometry,
    entity_type,
    get_db,
    is_closed_polyline,
    latest_validation_report,
    store_validation_report,
    validation_counts,
    now_iso,
    stable_id,
)
from .schema import CURRENT_SCAN_ID_SQL
from .result import ToolResult, error_result, ok_result

SeverityWeight = {"low": 4, "medium": 10, "high": 18, "critical": 30}


def _issue(issue_type: str,
           severity: str,
           message: str,
           handles: Optional[List[str]] = None,
           expected: Any = None,
           actual: Any = None,
           bbox: Optional[Tuple[float, float, float, float]] = None,
           evidence: Optional[Dict[str, Any]] = None,
           repair_hint: str = "",
           suggested_tools: Optional[List[str]] = None,
           object_ids: Optional[List[str]] = None) -> Dict[str, Any]:
    handles = handles or []
    issue_id = stable_id("val", issue_type, severity, ",".join(sorted(handles)), expected, actual)
    return {
        "issue_id": issue_id,
        "severity": severity,
        "issue_type": issue_type,
        "message": message,
        "handles": sorted(set(handles)),
        "object_ids": sorted(set(object_ids or [])),
        "expected": expected,
        "actual": actual,
        "bbox": bbox_dict(bbox),
        "evidence": evidence or {},
        "repair_hint": repair_hint,
        "suggested_tools": suggested_tools or [],
    }


def _enabled(checks: Optional[List[str]], name: str) -> bool:
    return not checks or name in checks


def _finite(value: Any) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _xyz(value: Any) -> tuple | None:
    """Only native coordinates can support a deletion. A missing Z is unknown."""
    if isinstance(value, (tuple, list)) and len(value) == 3 and all(map(_finite, value)):
        return tuple(value)
    return None


def _line_signature(entity: Dict[str, Any]) -> tuple | None:
    if entity_type(entity) not in {"line", "acdbline"}:
        return None
    geom = entity_geometry(entity)
    start = _xyz(geom.get("start", geom.get("start_point")))
    end = _xyz(geom.get("end", geom.get("end_point")))
    if start is None or end is None:
        return None
    if "length" in geom:
        length = geom["length"]
        if not _finite(length) or length < 0 or (start == end and length != 0):
            return None
        if not math.isclose(length, math.dist(start, end), abs_tol=2e-9):
            return None
    return (start, end) if start <= end else (end, start)


def _entity_signature(entity: Dict[str, Any]) -> tuple | None:
    """Compare fully specified 3D primitives without bounding-box or XY inference."""
    layer = entity.get("layer")
    if not isinstance(layer, str) or not layer.strip():
        return None
    kind = entity_type(entity)
    geometry = entity_geometry(entity)
    if kind in {"line", "acdbline"}:
        shape = _line_signature(entity)
        if not shape or shape[0] == shape[1]:
            return None
    elif kind in {"circle", "acdbcircle"}:
        center = _xyz(geometry.get("center"))
        normal = _xyz(geometry.get("normal"))
        radius = geometry.get("radius")
        if not center or not normal or not math.isclose(math.hypot(*normal), 1, abs_tol=2e-9):
            return None
        if not _finite(radius) or radius <= 0:
            return None
        shape = (center, radius, normal)
    else:
        # Equal extents or partial properties cannot identify arbitrary entities.
        return None
    style = (entity.get("color"), entity.get("linetype"), entity.get("lineweight"))
    return kind, layer.casefold(), style, shape


def open_boundary_signature(entity: dict) -> str | None:
    """Require a simple, planar, straight-edged profile before offering a new edge."""
    from .drawing_graph import _polygon_has_self_intersection

    geom = entity_geometry(entity)
    if entity_type(entity) not in {"acdbpolyline", "acdb2dpolyline", "polyline", "lwpolyline"}:
        return None
    vertices = geom.get("vertices")
    if geom.get("closed") is not False or not isinstance(vertices, list) or len(vertices) < 3:
        return None
    props = decode_json(entity.get("properties"))
    if not isinstance(props, dict) or props.get("scan_warning"):
        return None
    points = [_xyz(vertex) for vertex in vertices]
    if None in points or len(set(points)) != len(points) or len({p[2] for p in points}) != 1:
        return None
    bulges = geom.get("bulges")
    if bulges is not None and (
        not isinstance(bulges, list) or len(bulges) != len(points) - 1
        or not all(_finite(value) and value == 0 for value in bulges)
    ):
        return None
    x, y, _ = points[0]
    area2 = sum((a[0] - x) * (b[1] - y) - (b[0] - x) * (a[1] - y)
                for a, b in zip(points, points[1:]))
    if not _finite(area2) or abs(area2) <= 1e-9 or _polygon_has_self_intersection([p[:2] for p in points], 1e-9):
        return None
    return stable_id("boundary", entity_type(entity), entity.get("layer"), [tuple(map(float, p)) for p in points])


def _repair_evidence(database: CADDatabase, issues: list[dict]) -> dict[str, dict]:
    """Recheck cached repair targets in one scoped snapshot."""
    handles = {
        handle for issue in issues
        if issue.get("issue_type") in {"duplicate_entities", "zero_length_lines", "unclosed_polylines"}
        for handle in issue.get("handles", [])
    }
    if not handles:
        return {}
    check_hatches = any(issue.get("issue_type") == "duplicate_entities" for issue in issues)
    scope, params = database._entity_scope_clause("e")
    with database._conn() as conn:
        rows = conn.execute(
            f"""SELECT e.native_handle AS handle, e.type, e.layer, e.color, e.linetype, e.lineweight, e.geometry, e.properties
                FROM cad_entities e WHERE {scope}
                AND (e.native_handle IN (SELECT value FROM json_each(?))
                     OR (? AND lower(e.type) IN ('hatch', 'acdbhatch')))""",
            (*params, json.dumps(sorted(handles)), check_hatches),
        )
        return {row["handle"]: dict(row) for row in rows}


def _can_delete(issue_type: str, handles: list[str], evidence: dict[str, dict]) -> bool:
    if issue_type == "zero_length_lines" and len(handles) == 1:
        points = _line_signature(evidence.get(handles[0], {}))
        return bool(points and points[0] == points[1])
    if issue_type == "duplicate_entities" and len(handles) == 2:
        first, second = (_entity_signature(evidence.get(handle, {})) for handle in handles)
        return first is not None and first == second
    return False


def _hatch_boundaries(evidence: dict[str, dict]) -> set[str] | None:
    """Unknown hatch associations cannot establish that a duplicate is disposable."""
    protected = set()
    for entity in evidence.values():
        if entity_type(entity) not in {"hatch", "acdbhatch"}:
            continue
        geometry = entity_geometry(entity)
        if geometry.get("associative") is False:
            continue
        handles = geometry.get("boundary_handles")
        if not isinstance(handles, list) or not handles or not all(
            isinstance(h, str) and h.strip() and h.strip().upper() not in {"0", "NONE"} for h in handles
        ):
            return None
        protected.update(h.strip().upper() for h in handles)
    return protected


def _tiny_gap_issues(lines: List[Dict[str, Any]], tolerance: float = 1e-3) -> List[Dict[str, Any]]:
    endpoints: List[Tuple[str, tuple]] = []
    for entity in lines:
        points = _line_signature(entity)
        if points:
            endpoints.append((str(entity.get("handle")), points[0]))
            endpoints.append((str(entity.get("handle")), points[1]))
    issues = []
    for i, (h1, p1) in enumerate(endpoints):
        for h2, p2 in endpoints[i + 1:i + 80]:
            if h1 == h2:
                continue
            dist = math.dist(p1, p2)
            if 0.0 < dist <= tolerance:
                issues.append(_issue(
                    "tiny_gaps_between_endpoints",
                    "medium",
                    f"Line endpoints are separated by a tiny gap of {dist:g}.",
                    [h1, h2],
                    expected=0.0,
                    actual=dist,
                    evidence={"tolerance": tolerance, "p1": p1, "p2": p2},
                    repair_hint="Snap or extend endpoints together after confirming design intent.",
                    suggested_tools=["propose_repair_plan", "dry_run_cad_plan"],
                ))
    return issues


def _duplicate_issues(entities: list[dict], checks: list[str] | None, warnings: list[str]) -> list[dict]:
    """One fix per redundant primitive, even when both exact checks are enabled."""
    duplicates = _enabled(checks, "duplicate_entities")
    overlaps = _enabled(checks, "overlapping_lines")
    partial = bool(checks and "partial_line_overlaps" in checks)
    if not (duplicates or overlaps or partial):
        return []
    seen: dict[tuple, str] = {}
    issues = []
    skipped = 0
    for entity in entities:
        line = entity_type(entity) in {"line", "acdbline"}
        if not duplicates and not line:
            continue
        sig = _entity_signature(entity)
        if not sig:
            skipped += 1
            continue
        handle = str(entity.get("handle"))
        if sig not in seen:
            seen[sig] = handle
            continue
        if not (duplicates or overlaps):
            continue
        reasons = ["duplicate_entities"] if duplicates else []
        evidence = {"reasons": reasons}
        if duplicates:
            evidence["signature"] = str(sig)[:300]
        if line and overlaps:
            reasons.append("overlapping_lines")
            evidence["line_signature"] = sig[-1]
        issues.append(_issue(
            reasons[0], "medium",
            "Line overlaps another line with identical endpoints." if line else "Entity appears to duplicate another entity.",
            [seen[sig], handle],
            bbox=bbox_from_row(entity), evidence=evidence,
            repair_hint="Check hatch boundaries and design intent before removing a duplicate.",
            suggested_tools=["propose_repair_plan", "dry_run_cad_plan"],
        ))
    if duplicates and skipped:
        warnings.append(
            f"Duplicate detection skipped {skipped} entities. It compares lines with XYZ endpoints "
            "and circles with a 3D center, radius and unit normal on the same layer."
        )
    if partial:
        issues.extend(_partial_line_overlaps(seen))
    return issues


def _partial_line_overlaps(unique: dict[tuple, str]) -> list[dict]:
    """Sweep distinct collinear intervals. A shared endpoint alone is not an overlap."""
    supports: dict[tuple, list[tuple]] = {}
    for sig, handle in unique.items():
        if sig[0] not in {"line", "acdbline"}:
            continue
        start, end = sig[-1]
        # Lexicographic endpoint order is also interval order on this line.
        # Use the scanned decimal coordinates to avoid slope/intercept rounding.
        axis = next(i for i in range(3) if start[i] != end[i])
        p, q = (tuple(Fraction(str(v)) for v in point) for point in (start, end))
        slope = tuple((b - a) / (q[axis] - p[axis]) for a, b in zip(p, q))
        intercept = tuple(a - m * p[axis] for a, m in zip(p, slope))
        supports.setdefault((sig[:-1], slope, intercept), []).append((start, end, handle))
    issues = []
    for group in supports.values():
        active = []
        for start, end, handle in sorted(group):
            active = [(tip, other) for tip, other in active if tip > start]
            for tip, other in active:
                issues.append(_issue(
                    "partial_line_overlaps", "medium", "Distinct collinear lines share a segment.",
                    [other, handle], evidence={"review_only": True, "shared_segment": [start, min(tip, end)]},
                    repair_hint="Check hatch boundaries and design intent before trimming the shared segment.",
                ))
            active.append((end, handle))
    return issues


def _document_scope_error(database: CADDatabase,
                          active_document: Optional[Dict[str, Any]]) -> Optional[ToolResult]:
    if active_document is None:
        return None
    ctx = database.get_context()
    scanned_path = normalize_drawing_path(ctx.drawing_path)
    active_raw_path = active_document.get("full_name")
    if active_raw_path is None:
        # Backward compatibility for callers that supply only a file-valued
        # path. AutoCAD's document Path is a directory and is deliberately not
        # used when full_name is present but empty for an unsaved drawing.
        active_raw_path = active_document.get("path")
    active_path = normalize_drawing_path(active_raw_path)
    scope = {
        "scanned_path": scanned_path,
        "active_path": active_path,
        "scanned_drawing_id": ctx.drawing_id,
        "expected_drawing_id": make_drawing_id(ctx.drawing_name, scanned_path) if scanned_path else "",
        "scanned_fingerprint": drawing_file_fingerprint(scanned_path),
    }
    if active_document.get("error") or active_document.get("success") is False:
        return error_result(
            "Active AutoCAD document identity is unavailable; rescan before validation.",
            data={"error_code": "active_document_unavailable", "scope": scope},
            next_tools=["get_document_info", "scan_all_entities", "validate_geometry"],
        )
    path_mismatch = bool(scanned_path or active_path) and scanned_path != active_path
    id_mismatch = bool(scanned_path) and ctx.drawing_id != scope["expected_drawing_id"]
    if not scanned_path and not active_path and active_document.get("name"):
        id_mismatch = str(active_document["name"]).casefold() != ctx.drawing_name.casefold()
        if live_id := active_document.get("unsaved_drawing_id"):
            scope["expected_drawing_id"] = live_id
            id_mismatch = id_mismatch or live_id != ctx.drawing_id
    if path_mismatch or id_mismatch:
        return error_result(
            "Active document and scanned drawing scope differ; rescan the active document before scoring.",
            data={
                "error_code": "drawing_scope_mismatch",
                "scope": scope,
                "path_mismatch": path_mismatch,
                "drawing_id_mismatch": id_mismatch,
            },
            next_tools=["scan_all_entities", "validate_geometry"],
        )
    return None


def validate_geometry(checks: Optional[List[str]] = None,
                      database: Optional[CADDatabase] = None,
                      active_document: Optional[Dict[str, Any]] = None, *,
                      annotation_boxes: Optional[List[dict]] = None) -> ToolResult:
    if annotation_boxes is not None and (
        not isinstance(annotation_boxes, list) or not all(map(valid_box, annotation_boxes))
    ):
        return error_result("Each annotation box needs bbox [xmin,ymin,xmax,ymax] and optional owner handles.")
    db = get_db(database)
    scope_error = _document_scope_error(db, active_document)
    if scope_error is not None:
        return scope_error
    scan = db.get_scan_state()
    if scan and not scan.get("complete"):
        return error_result(
            "Whole-drawing validation needs a complete, current scan.",
            data={"error_code": "scan_incomplete", "scan": scan},
            next_tools=["scan_all_entities"],
        )
    ensure_understanding_schema(db)
    entities = all_entities(db)
    blocks = all_blocks(db)
    issues: List[Dict[str, Any]] = []
    warnings = []
    lines = [entity for entity in entities if entity_type(entity) in {"line", "acdbline"}]
    polylines = [entity for entity in entities if "polyline" in entity_type(entity)]

    if _enabled(checks, "zero_length_lines"):
        for entity in lines:
            points = _line_signature(entity)
            length = math.dist(*points) if points else None
            if length is not None and length <= 1e-9:
                issues.append(_issue(
                    "zero_length_lines",
                    "high",
                    "Line has zero or near-zero length.",
                    [str(entity.get("handle"))],
                    expected="length > 0",
                    actual=length,
                    bbox=bbox_from_row(entity),
                    repair_hint="Delete or redraw the line after confirming it is not intentional.",
                    suggested_tools=["propose_repair_plan", "dry_run_cad_plan"],
                ))

    issues.extend(_duplicate_issues(entities, checks, warnings))

    if _enabled(checks, "tiny_gaps_between_endpoints"):
        issues.extend(_tiny_gap_issues(lines))

    if _enabled(checks, "unclosed_polylines"):
        for entity in polylines:
            geom = entity_geometry(entity)
            if not is_closed_polyline(entity) and geom.get("closed") is not None:
                issues.append(_issue(
                    "unclosed_polylines",
                    "medium",
                    "Polyline is not closed but may represent a profile.",
                    [str(entity.get("handle"))],
                    expected="closed profile when used as boundary",
                    actual={"closed": bool(geom.get("closed"))},
                    evidence={"review_only": True, "boundary_signature": open_boundary_signature(entity)},
                    bbox=bbox_from_row(entity),
                    repair_hint="Close the polyline only if it is intended as a boundary.",
                    suggested_tools=["propose_repair_plan"],
                ))

    annotation_coverage = {"status": "disabled", "box_count": len(annotation_boxes or [])}
    if _enabled(checks, "annotation_overlap"):
        if checks and not annotation_boxes:
            warnings.append("Annotation overlap was not checked. Supply annotation_boxes for the text to protect.")
        for handle, shape, bounds, owners in annotation_crossings(
            entities, annotation_boxes or [], warnings, coverage=annotation_coverage,
        ):
            shape_key = "curve" if isinstance(shape, dict) else "segment"
            issues.append(_issue(
                "annotation_overlap", "high", "Geometry enters a reserved annotation box.",
                [handle, *owners], expected={"clear_box": bounds}, actual={"crossing_handle": handle},
                bbox=tuple(bounds), evidence={shape_key: shape, "owner_handles": owners},
                repair_hint="Inspect the crossing and reposition the annotation or break the line if appropriate.",
            ))

    if _enabled(checks, "missing_dimensions_candidate"):
        dimensional = [entity for entity in entities if "dimension" in entity_type(entity)]
        if len(entities) >= 5 and not dimensional:
            issues.append(_issue(
                "missing_dimensions_candidate",
                "low",
                "Drawing has geometry but no scanned dimension entities.",
                [],
                expected="at least one dimension for production drawings",
                actual=0,
                repair_hint="Add dimensions where required by the drawing standard.",
                suggested_tools=["add_linear_dimension", "add_radial_dimension"],
            ))

    if _enabled(checks, "dimension_value_mismatch"):
        with db._conn() as conn:
            rows = conn.execute(f'''
                SELECT constraint_id, target_handles, value, actual, tolerance, status
                FROM cad_constraints
                WHERE workspace_id = ? AND drawing_id = ?
                  AND conversation_id = ? AND thread_id = ?
                  AND scan_id={CURRENT_SCAN_ID_SQL} AND status = 'violated'
            ''', tuple(current_scope(db).values())).fetchall()
        for row in rows:
            handles = decode_json(row["target_handles"], [])
            issues.append(_issue(
                "dimension_value_mismatch",
                "high",
                "Constraint value does not match actual geometry.",
                [str(handle) for handle in handles],
                expected=row["value"],
                actual=row["actual"],
                evidence={"constraint_id": row["constraint_id"], "tolerance": row["tolerance"]},
                repair_hint="Inspect the dimension binding before editing geometry or annotation.",
                suggested_tools=["get_drawing_constraints", "explain_entity"],
            ))

    if _enabled(checks, "wrong_or_empty_layer"):
        for entity in entities:
            layer = str(entity.get("layer") or "")
            if not layer:
                issues.append(_issue(
                    "wrong_or_empty_layer",
                    "medium",
                    "Entity has an empty layer name.",
                    [str(entity.get("handle"))],
                    expected="non-empty layer",
                    actual=layer,
                    bbox=bbox_from_row(entity),
                    repair_hint="Move the entity to an appropriate layer.",
                    suggested_tools=["set_entity_properties"],
                ))

    if _enabled(checks, "out_of_extents_geometry"):
        valid_bboxes = [bbox_from_row(entity) for entity in entities if bbox_from_row(entity)]
        if valid_bboxes:
            min_x = min(b[0] for b in valid_bboxes)
            min_y = min(b[1] for b in valid_bboxes)
            max_x = max(b[2] for b in valid_bboxes)
            max_y = max(b[3] for b in valid_bboxes)
            width = max(max_x - min_x, 1e-9)
            height = max(max_y - min_y, 1e-9)
            padded = (min_x - width * 10, min_y - height * 10, max_x + width * 10, max_y + height * 10)
            for entity in entities:
                bbox = bbox_from_row(entity)
                if bbox and not bbox_intersects(bbox, padded):
                    issues.append(_issue(
                        "out_of_extents_geometry",
                        "low",
                        "Entity lies far outside the main extents.",
                        [str(entity.get("handle"))],
                        bbox=bbox,
                        evidence={"main_extents": [min_x, min_y, max_x, max_y]},
                        repair_hint="Review whether this is stray geometry.",
                        suggested_tools=["explain_entity"],
                    ))

    if _enabled(checks, "unresolved_or_empty_blocks"):
        for block in blocks:
            if not block.get("is_layout") and int(block.get("entity_count") or 0) == 0:
                issues.append(_issue(
                    "unresolved_or_empty_blocks",
                    "low",
                    "Block definition has no scanned entities.",
                    [],
                    expected="entity_count > 0",
                    actual=block.get("entity_count"),
                    evidence={"block": block.get("name"), "path": block.get("path", "")},
                    repair_hint="Purge unused blocks or reload unresolved references if needed.",
                    suggested_tools=["get_all_blocks", "purge_drawing"],
                ))

    penalty = sum(SeverityWeight.get(issue["severity"], 4) for issue in issues
                  if not issue["evidence"].get("review_only"))
    score = max(0.0, 100.0 - penalty)
    report = {
        "passed": not any(issue["severity"] in {"high", "critical"} for issue in issues),
        "score": round(score, 2),
        "issue_count": len(issues),
        **validation_counts(issues),
        "issues": issues,
        "coverage": {"annotation_overlap": annotation_coverage},
        "generated_at": now_iso(),
        "scope": {
            "drawing_id": db.get_context().drawing_id,
            "drawing_path": normalize_drawing_path(db.get_context().drawing_path),
            "document_fingerprint": drawing_file_fingerprint(db.get_context().drawing_path),
        },
        "recommended_next_tools": ["propose_repair_plan", "export_view_image_with_mapping"] if issues else ["summarize_drawing"],
    }
    if not store_validation_report(db, report, expected_scan=scan):
        return error_result(
            "The scan changed during validation. Discarded the report.",
            data={"error_code": "scan_changed"}, next_tools=["scan_all_entities", "validate_geometry"],
        )
    return ok_result(
        f"Validation completed with {len(issues)} issues.",
        data={"validation_report": report},
        warnings=warnings,
        handles=sorted({handle for issue in issues for handle in issue.get("handles", [])}),
        next_tools=report["recommended_next_tools"],
    )


def get_validation_report(database: Optional[CADDatabase] = None) -> ToolResult:
    report = latest_validation_report(get_db(database))
    if not report:
        return ok_result(
            "No validation report is cached yet.",
            data={"validation_report": None},
            warnings=["Run validate_geometry first to create a report."],
            next_tools=["validate_geometry"],
        )
    return ok_result(
        f"Loaded validation report with {report.get('issue_count', 0)} issues.",
        data={"validation_report": report},
        handles=sorted({handle for issue in report.get("issues", []) for handle in issue.get("handles", [])}),
        next_tools=["propose_repair_plan", "build_drawing_ir"],
    )


def propose_repair_plan(issue_ids: List[str], database: Optional[CADDatabase] = None, *,
                        boundary_handles: Optional[List[str]] = None) -> ToolResult:
    database = get_db(database)
    scan = database.get_scan_state()
    if scan and not scan.get("complete"):
        return error_result(
            "A complete current scan is required before proposing repairs.",
            next_tools=["scan_all_entities", "validate_geometry"],
        )
    report = latest_validation_report(database)
    if not report:
        return error_result("No validation report is available.", next_tools=["validate_geometry"])
    selected = [
        issue for issue in report.get("issues", [])
        if not issue_ids or issue.get("issue_id") in issue_ids
    ]
    steps = []
    preconditions = []
    affected: List[str] = []
    alternatives: List[Dict[str, Any]] = []
    risk_levels: List[str] = []
    scheduled: set[str] = set()
    if boundary_handles is not None and (
        not isinstance(boundary_handles, list) or not all(isinstance(h, str) and h.strip() for h in boundary_handles)
    ):
        return error_result("Expected a list of explicit boundary handles.")
    boundaries = {handle.upper() for handle in boundary_handles or []}
    evidence = _repair_evidence(database, selected)
    hatch_boundaries = _hatch_boundaries(evidence)
    for index, issue in enumerate(selected, start=1):
        handles = list(dict.fromkeys(str(handle) for handle in issue.get("handles", []) if handle))
        affected.extend(handles)
        issue_type = issue.get("issue_type")
        suggestion = {"issue_id": issue.get("issue_id"), "handles": handles}
        rationale = issue.get("repair_hint") or "Inspect the drawing and confirm design intent."
        target = handles[-1] if handles else None
        postconditions = []
        if not target or target in scheduled:
            alternatives.append({**suggestion, "option": "manual_review", "reason": rationale})
            continue
        if _can_delete(issue_type, handles, evidence):
            if issue_type == "duplicate_entities" and (
                hatch_boundaries is None or target.upper() in hatch_boundaries
            ):
                alternatives.append({
                    **suggestion, "option": "manual_review",
                    "reason": ("Hatch references are incomplete. Rescan with detail_level='full' or inspect the boundaries."
                               if hatch_boundaries is None else f"{target} is referenced by a hatch boundary."),
                })
                continue
            op, args, step_risk = "delete_entity", {"handle": target}, "high"
            alternatives.append({
                **suggestion, "option": "keep_geometry",
                "reason": "Check for intentional construction geometry or stacked disciplines before deleting.",
            })
        elif issue_type in {"zero_length_lines", "duplicate_entities"}:
            alternatives.append({
                **suggestion, "option": "manual_review",
                "reason": "Current 3D geometry does not confirm the deletion. Rescan and inspect the affected entities.",
            })
            continue
        elif issue_type == "unclosed_polylines":
            signature = (issue.get("evidence") or {}).get("boundary_signature")
            if (len(handles) != 1 or target.upper() not in boundaries or not signature
                    or signature != open_boundary_signature(evidence.get(target, {}))):
                alternatives.append({
                    **suggestion, "option": "manual_review",
                    "reason": "Closing requires an explicit boundary handle and an unchanged, simple polygon.",
                })
                continue
            op, args, step_risk = "set_entity_properties", {"handle": target, "closed": True}, "medium"
            preconditions.append({"type": "open_boundary", "target": target, "value": signature})
            postconditions = [{"type": "closed", "target": target, "value": True}]
        elif issue_type == "wrong_or_empty_layer":
            op, args, step_risk = "set_entity_properties", {"handle": target, "layer": "0"}, "low"
            postconditions = [{"type": "layer", "target": target, "value": "0"}]
        else:
            # A missing dimension, a tiny gap or an ambiguous binding needs an operator's
            # choice of geometry. Moving the entire entity can create a new gap elsewhere.
            alternatives.append({**suggestion, "option": "manual_review", "reason": rationale})
            continue
        steps.append({
            "step_id": f"repair_{index}",
            "op": op,
            "args": args,
            "expect": {"issue_type": issue_type},
            "postconditions": postconditions,
            "depends_on": [],
            "writes": True,
            "risk_level": step_risk,
            "rationale": rationale,
        })
        scheduled.add(target)
        risk_levels.append(step_risk)
    if database.get_scan_state() != scan:
        return error_result(
            "The scan changed while checking repair targets. Validate the current scan before retrying.",
            next_tools=["scan_all_entities", "validate_geometry"],
        )
    risk = "high" if "high" in risk_levels else "medium" if "medium" in risk_levels else "low"
    if any(issue.get("severity") in {"high", "critical"} for issue in selected) and risk == "low":
        risk = "medium"
    plan = {
        "plan_id": stable_id("plan", "repair", ",".join(issue_ids or []), report.get("generated_at"), preconditions),
        "description": "Repair plan proposed from validation issues.",
        "units": "drawing_units",
        "steps": steps,
        "preconditions": preconditions,
        "constraints": [],
        "risk_level": risk,
        "requires_confirmation": True,
        "dry_run_available": bool(steps),
        "affected_handles": sorted(set(affected)),
        "alternatives": alternatives,
    }
    return ok_result(
        f"Proposed repair plan with {len(steps)} steps.",
        data={"plan": plan, "issues": selected},
        handles=plan["affected_handles"],
        warnings=["This tool only proposes repairs; it does not modify the DWG."],
        next_tools=["validate_cad_plan", "dry_run_cad_plan"] if steps else ["get_validation_report"],
    )
