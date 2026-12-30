"""Build CAD-IR from the existing scanned SQLite metadata."""

from __future__ import annotations

import json
from tempfile import NamedTemporaryFile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.cad_database import CADDatabase
from src.operation_result import failure_message

from . import image_evidence
from .common import (
    bbox_dict,
    bbox_from_row,
    clean_row,
    decode_json,
    ensure_understanding_schema,
    get_db,
    now_iso,
)
from .ir_query import IRReader, entity_predicate
from .ir import (
    BlockIR,
    CAD_IR_SCHEMA_VERSION,
    CadIRManifest,
    CadIRQuality,
    DrawingIRV2,
    DrawingOverviewIR,
    LayerIR,
    to_dict,
)

IR_SECTIONS = [
    "overview",
    "entities",
    "layers",
    "blocks",
    "topology",
    "semantics",
    "constraints",
    "validation",
    "views",
    "vlm_findings",
    "quality",
]
DEFAULT_ENTITY_LIMIT = 1000
AGENT_ENTITY_LIMIT = 50
AGENT_SECTIONS = ["overview", "entities"]
MAX_ENTITY_LIMIT = 100000


def _layer_ir(layer: Dict[str, Any], entity_counts: Dict[str, int]) -> Dict[str, Any]:
    name = str(layer.get("name") or "")
    return to_dict(
        LayerIR(
            name=name,
            color=layer.get("color", 7),
            linetype=str(layer.get("linetype") or "Continuous"),
            lineweight=layer.get("lineweight", -1.0),
            is_frozen=bool(layer.get("is_frozen", False)),
            is_locked=bool(layer.get("is_locked", False)),
            is_on=bool(layer.get("is_on", True)),
            is_plottable=bool(layer.get("is_plottable", True)),
            description=str(layer.get("description") or ""),
            handle=str(layer.get("handle") or ""),
            entity_count=int(entity_counts.get(name, 0)),
        )
    )


def _implicit_layer_ir(name: str, entity_count: int) -> Dict[str, Any]:
    return to_dict(LayerIR(name=name, entity_count=int(entity_count)))


def _block_ir(block: Dict[str, Any]) -> Dict[str, Any]:
    origin = [
        float(block.get("origin_x") or 0.0),
        float(block.get("origin_y") or 0.0),
        float(block.get("origin_z") or 0.0),
    ]
    return to_dict(
        BlockIR(
            name=str(block.get("name") or ""),
            entity_count=int(block.get("entity_count") or block.get("count") or 0),
            is_layout=bool(block.get("is_layout", False)),
            is_xref=bool(block.get("is_xref", False)),
            origin=origin,
            path=str(block.get("path") or ""),
        )
    )


def _read_semantic_objects(reader: IRReader) -> List[Dict[str, Any]]:
    rows = reader.thread_rows(
        "object_id, object_type, label, source, confidence, bbox_min_x, bbox_min_y, bbox_max_x, bbox_max_y, entity_handles, properties, created_at",
        "cad_semantic_objects",
        "object_type, label, object_id",
    )
    objects = []
    for row in rows:
        item = clean_row(dict(row))
        bbox = None
        if item.get("bbox_min_x") is not None:
            bbox = (
                float(item["bbox_min_x"]),
                float(item["bbox_min_y"]),
                float(item["bbox_max_x"]),
                float(item["bbox_max_y"]),
            )
        item["bbox"] = bbox_dict(bbox)
        for key in ("bbox_min_x", "bbox_min_y", "bbox_max_x", "bbox_max_y"):
            item.pop(key, None)
        item["entity_handles"] = decode_json(item.get("entity_handles"), [])
        item["properties"] = decode_json(item.get("properties"))
        objects.append(item)
    return objects


def _read_semantic_relations(reader: IRReader) -> List[Dict[str, Any]]:
    rows = reader.thread_rows(
        "relation_id, from_object_id, to_object_id, relation_type, confidence, evidence",
        "cad_semantic_relations",
        "relation_type, relation_id",
    )
    relations = []
    for row in rows:
        item = clean_row(dict(row))
        item["evidence"] = decode_json(item.get("evidence"))
        relations.append(item)
    return relations


def _read_constraints(reader: IRReader) -> List[Dict[str, Any]]:
    rows = reader.thread_rows(
        "constraint_id, constraint_type, source, target_handles, target_object_ids, value, actual, tolerance, unit, confidence, status, evidence, created_at",
        "cad_constraints",
        "constraint_type, constraint_id",
    )
    constraints = []
    for row in rows:
        item = clean_row(dict(row))
        item["target_handles"] = decode_json(item.get("target_handles"), [])
        item["target_object_ids"] = decode_json(item.get("target_object_ids"), [])
        item["evidence"] = decode_json(item.get("evidence"))
        constraints.append(item)
    return constraints


def _read_views(reader: IRReader) -> List[Dict[str, Any]]:
    rows = reader.thread_rows(
        "snapshot_id, image_path, overlay_image_path, context_json_path, snapshot_data, created_at",
        "cad_view_snapshots",
        "created_at DESC, snapshot_id",
    )
    views = []
    for row in rows:
        item = clean_row(dict(row))
        data = decode_json(item.pop("snapshot_data", "{}"))
        merged = {**data, **item} if isinstance(data, dict) else item
        views.append(image_evidence.snapshot_metadata(vars(reader.ctx), merged))
    return views


def _read_vlm_findings(reader: IRReader) -> List[Dict[str, Any]]:
    rows = reader.thread_rows(
        "finding_id, snapshot_id, source_model, prompt_version, issue_type, severity, status, confidence, overlay_id, pixel_bbox, world_bbox, claimed_handles, grounded_handles, grounding_candidates, evidence, raw_finding, created_at",
        "cad_vlm_findings",
        "created_at DESC, finding_id",
    )
    findings = []
    for row in rows:
        item = clean_row(dict(row))
        for key in (
            "pixel_bbox",
            "world_bbox",
            "claimed_handles",
            "grounded_handles",
            "grounding_candidates",
            "evidence",
            "raw_finding",
        ):
            default = [] if key in {"pixel_bbox", "claimed_handles", "grounded_handles", "grounding_candidates"} else {}
            item[key] = decode_json(item.get(key), default)
        findings.append(item)
    return findings


def _maybe_rescan(rescan: bool, full: bool) -> Optional[str]:
    if not rescan:
        return None
    from src.cad_tools import query_tools

    result = query_tools.scan_all_entities(
        clear_db=True,
        max_entities=10000,
        clear_annotations=False,
        detail_level="standard",
        include_bounding_boxes=True,
        derive_topology=True,
        topology_detail="full" if full else "summary",
    )
    if failure := failure_message(result):
        raise ValueError(f"Rescan failed: {failure}")
    return result


def _normalize_sections(sections: Optional[Any]) -> Tuple[List[str], List[str]]:
    if sections is None:
        return list(IR_SECTIONS), []
    if isinstance(sections, str):
        raw_sections = [section.strip() for section in sections.replace(";", ",").split(",")]
    else:
        raw_sections = [str(section).strip() for section in sections]

    aliases = {
        "all": "all",
        "entity": "entities",
        "entity_index": "entities",
        "semantic": "semantics",
        "semantic_objects": "semantics",
        "constraint": "constraints",
        "validation_report": "validation",
        "view": "views",
        "vlm": "vlm_findings",
        "vlm_review": "vlm_findings",
        "vlm_findings": "vlm_findings",
    }
    normalized: List[str] = []
    ignored: List[str] = []
    for raw in raw_sections:
        key = aliases.get(raw.lower(), raw.lower())
        if not key:
            continue
        if key == "all":
            return list(IR_SECTIONS), []
        if key not in IR_SECTIONS:
            ignored.append(raw)
            continue
        if key not in normalized:
            normalized.append(key)
    warnings = [f"Ignored unknown CAD-IR section(s): {', '.join(ignored)}."] if ignored else []
    return normalized, warnings


def _handle(entity: Dict[str, Any]) -> str:
    return str(entity.get("handle") or entity.get("native_handle") or "")


def _counts_by_value(items: Sequence[Dict[str, Any]], key: str) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for item in items:
        value = str(item.get(key) or "unknown")
        counts[value] = counts.get(value, 0) + 1
    return dict(sorted(counts.items()))


def _quality_issue(
    severity: str,
    issue_type: str,
    message: str,
    handles: Optional[List[str]] = None,
    evidence: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    issue = {
        "severity": severity,
        "issue_type": issue_type,
        "message": message,
    }
    if handles:
        issue["handles"] = handles[:20]
    if evidence:
        issue["evidence"] = evidence
    return issue


def _unique_append(values: List[str], *items: str) -> None:
    for item in items:
        if item and item not in values:
            values.append(item)


def _constraint_flags_by_handle(
    constraints: Sequence[Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    flags: Dict[str, Dict[str, Any]] = {}
    for constraint in constraints:
        status = str(constraint.get("status") or "unknown")
        ctype = str(constraint.get("constraint_type") or "constraint")
        for handle in constraint.get("target_handles", []) or []:
            item = flags.setdefault(
                str(handle),
                {
                    "count": 0,
                    "statuses": set(),
                    "types": set(),
                },
            )
            item["count"] += 1
            item["statuses"].add(status)
            item["types"].add(ctype)
    return {
        handle: {
            "count": item["count"],
            "statuses": sorted(item["statuses"]),
            "types": sorted(item["types"]),
        }
        for handle, item in flags.items()
    }


def _validation_flags_by_handle(
    validation: Dict[str, Any],
) -> Dict[str, Dict[str, Any]]:
    flags: Dict[str, Dict[str, Any]] = {}
    for issue in validation.get("issues", []) or []:
        severity = str(issue.get("severity") or "unknown")
        issue_type = str(issue.get("issue_type") or "validation_issue")
        for handle in issue.get("handles", []) or []:
            item = flags.setdefault(
                str(handle),
                {
                    "count": 0,
                    "severities": set(),
                    "issue_types": set(),
                },
            )
            item["count"] += 1
            item["severities"].add(severity)
            item["issue_types"].add(issue_type)
    return {
        handle: {
            "count": item["count"],
            "severities": sorted(item["severities"]),
            "issue_types": sorted(item["issue_types"]),
        }
        for handle, item in flags.items()
    }


def _entity_index_item(
    entity: Dict[str, Any],
    semantic_tags: List[str],
    constraint_flags: Dict[str, Dict[str, Any]],
    validation_flags: Dict[str, Dict[str, Any]],
    include_raw: bool,
) -> Dict[str, Any]:
    handle = _handle(entity)
    entity_type = str(entity.get("type") or entity.get("entity_type") or "Unknown")
    bbox = bbox_from_row(entity)
    primitive_count = entity["primitive_count"]
    relation_count = entity["relation_count"]
    has_summary = bool(entity["has_summary"])
    topology_detail = "full" if primitive_count or relation_count else "summary" if has_summary else "none"
    item: Dict[str, Any] = {
        "handle": handle,
        "entity_type": entity_type,
        "object_name": str(entity.get("name") or entity_type),
        "layer": str(entity.get("layer") or "0"),
        "bbox": bbox_dict(bbox),
        "semantic_tags": semantic_tags,
        "topology": {
            "detail": topology_detail,
            "has_summary": has_summary,
            "primitive_count": primitive_count,
            "relation_count": relation_count,
        },
        "flags": {
            "has_bbox": bbox is not None,
            "has_topology": has_summary,
            "has_semantics": bool(semantic_tags),
            "has_constraints": handle in constraint_flags,
            "has_validation_issues": handle in validation_flags,
        },
    }
    if handle in constraint_flags:
        item["constraint_flags"] = constraint_flags[handle]
    if handle in validation_flags:
        item["validation_flags"] = validation_flags[handle]
    if include_raw:
        item.update(
            {
                "color": entity.get("color", 256),
                "linetype": str(entity.get("linetype") or "ByLayer"),
                "visible": bool(entity.get("visible", 1)),
                "geometry": decode_json(entity.get("geometry")),
                "properties": decode_json(entity.get("properties")),
            }
        )
    return item


def _layer_section(layers: Sequence[Dict[str, Any]], layer_counts: Dict[str, int]) -> Dict[str, Any]:
    by_name = {str(layer.get("name") or ""): _layer_ir(layer, layer_counts) for layer in layers}
    for name, count in layer_counts.items():
        by_name.setdefault(name, _implicit_layer_ir(name, count))
    items = [by_name[name] for name in sorted(by_name)]
    return {"count": len(items), "items": items}


def _default_validation() -> Dict[str, Any]:
    return {
        "passed": None,
        "score": None,
        "issue_count": 0,
        "issues": [],
        "generated_at": "",
        "recommended_next_tools": ["validate_geometry"],
    }


def _build_quality(
    stats: dict,
    validation: dict,
    page: dict,
    *,
    include_entities: bool,
) -> Dict[str, Any]:
    counts = stats["counts"]
    total_entities = counts["entities"]
    missing_bbox = stats["missing_bbox"]
    missing_topology = stats["missing_topology"]
    topology_detail = (
        "none"
        if not counts["topology_summaries"]
        else "full_or_partial"
        if counts["topology_primitives"] or counts["topology_relations"]
        else "summary"
    )
    # A topology-only request uses the same filtered page for its summaries,
    # but it does not include the entity index itself.
    included_entity_count = page["count"] if include_entities else 0
    entity_truncated = include_entities and page["truncated"]
    validation_has_report = bool(validation.get("generated_at"))
    issue_count = int(validation.get("issue_count") or len(validation.get("issues", []) or []))
    recommended_next_tools: List[str] = []
    issues: List[Dict[str, Any]] = []

    if total_entities == 0:
        issues.append(
            _quality_issue(
                "warning",
                "empty_scan",
                "CAD-IR contains no scanned entities.",
            )
        )
        _unique_append(recommended_next_tools, "scan_all_entities")
    if missing_bbox:
        issues.append(
            _quality_issue(
                "warning",
                "missing_bbox",
                f"{missing_bbox} scanned entity/entities do not have a usable bounding box.",
                stats["bbox_sample"],
            )
        )
        _unique_append(recommended_next_tools, "scan_all_entities")
    if missing_topology and total_entities:
        issues.append(
            _quality_issue(
                "warning",
                "missing_topology_summary",
                f"{missing_topology} scanned entity/entities do not have topology summaries.",
                stats["topology_sample"],
            )
        )
        _unique_append(recommended_next_tools, "scan_all_entities")
    elif topology_detail == "summary" and total_entities:
        issues.append(
            _quality_issue(
                "info",
                "summary_only_topology",
                "Topology summaries exist, but primitive/relation topology was not captured.",
                evidence={"recommended_topology_detail": "full"},
            )
        )
    if not counts["semantic_objects"] and total_entities:
        issues.append(
            _quality_issue(
                "info",
                "semantics_not_detected",
                "No semantic objects are cached for this thread.",
            )
        )
        _unique_append(recommended_next_tools, "detect_semantic_objects")
    if not counts["constraints"] and total_entities:
        issues.append(
            _quality_issue(
                "info",
                "constraints_not_extracted",
                "No drawing constraints are cached for this thread.",
            )
        )
        _unique_append(recommended_next_tools, "bind_all_dimensions", "extract_drawing_constraints")
    if not validation_has_report and total_entities:
        issues.append(
            _quality_issue(
                "info",
                "validation_not_run",
                "No cached validation report exists for this thread.",
            )
        )
        _unique_append(recommended_next_tools, "validate_geometry")
    if not counts["views"] and total_entities:
        issues.append(
            _quality_issue(
                "info",
                "no_view_snapshots",
                "No mapped view snapshots are cached for visual grounding.",
            )
        )
        _unique_append(recommended_next_tools, "export_view_image_with_mapping")
    if entity_truncated:
        issues.append(
            _quality_issue(
                "warning",
                "entity_index_truncated",
                f"Entity section contains {included_entity_count} of {page['total']} matching entities.",
                evidence={"entity_limit": page["limit"], "entity_offset": page["offset"]},
            )
        )

    scan_state = (
        "empty" if total_entities == 0 else "scanned_with_gaps" if missing_bbox or missing_topology else "scanned"
    )
    coverage = {
        "entities": {
            "total": total_entities,
            "matched": page.get("total", total_entities),
            "included_in_ir": included_entity_count,
            "truncated": entity_truncated,
        },
        "bbox": {
            "with_bbox": total_entities - missing_bbox,
            "missing": missing_bbox,
            "ratio": round((total_entities - missing_bbox) / total_entities, 3) if total_entities else 0.0,
        },
        "topology": {
            "detail_level": topology_detail,
            "summary_count": counts["topology_summaries"],
            "missing_summary_count": missing_topology,
            "primitive_count": counts["topology_primitives"],
            "relation_count": counts["topology_relations"],
            "ratio": round(counts["topology_summaries"] / total_entities, 3) if total_entities else 0.0,
        },
        "semantics": {
            "object_count": counts["semantic_objects"],
            "relation_count": counts["semantic_relations"],
            "tagged_entity_count": stats["tagged"],
            "ratio": round(stats["tagged"] / total_entities, 3) if total_entities else 0.0,
        },
        "constraints": {
            "constraint_count": counts["constraints"],
            "status_counts": stats["constraint_status"],
        },
        "validation": {
            "has_report": validation_has_report,
            "passed": validation.get("passed") if validation_has_report else None,
            "issue_count": issue_count,
            "score": validation.get("score") if validation_has_report else None,
        },
        "views": {
            "snapshot_count": counts["views"],
        },
        "vlm_findings": {
            "finding_count": counts["vlm_findings"],
            "status_counts": stats["finding_status"],
            "grounded_count": stats["grounded"],
        },
    }
    return to_dict(
        CadIRQuality(
            scan_state=scan_state,
            coverage=coverage,
            issues=issues,
            recommended_next_tools=recommended_next_tools,
        )
    )


def _entity_section(reader: IRReader, entities: list[dict], page: dict, include_raw: bool, report: dict) -> dict:
    handles = [_handle(entity) for entity in entities]
    tags, constraints, issues = reader.entity_annotations(handles, has_report=bool(report.get("issue_count")))
    constraint_flags = _constraint_flags_by_handle(constraints)
    validation_flags = _validation_flags_by_handle({"issues": issues})
    items = [
        _entity_index_item(entity, tags.get(_handle(entity), []), constraint_flags, validation_flags, include_raw)
        for entity in entities
    ]
    return {**page, "include_raw": include_raw, "items": items}


def _topology_section(
    reader: IRReader,
    counts: dict,
    entities: list[dict],
    page: dict,
    limit: int | None,
    primitive_offset: int,
    relation_offset: int,
    warnings: list[str],
) -> dict:
    summaries = reader.summaries([_handle(entity) for entity in entities])
    result = {
        "summary": summaries,
        "counts": {"summary": len(summaries)},
        "pages": {"summary_entities": page},
    }
    for name, offset in (("primitives", primitive_offset), ("relations", relation_offset)):
        total = counts["topology_" + name]
        items, info = reader.topology_page(name, total if limit is None else limit, offset, total)
        result[name] = items
        result["pages"][name] = info
        result["counts"][name] = len(items)
        if info["truncated"]:
            warnings.append(f"Topology {name} truncated to {len(items)} of {info['total']} matching rows.")
    return result


def _detail_sections(reader: IRReader, requested: list[str], stats: dict, validation: dict) -> dict:
    sections = {}
    if "layers" in requested:
        sections["layers"] = _layer_section(reader.named_rows("cad_layers"), reader.distribution("layer"))
    if "blocks" in requested:
        blocks = [_block_ir(row) for row in reader.named_rows("cad_blocks")]
        sections["blocks"] = {"count": len(blocks), "items": blocks}
    if "semantics" in requested:
        objects = _read_semantic_objects(reader)
        relations = _read_semantic_relations(reader)
        sections["semantics"] = {
            "objects": objects,
            "relations": relations,
            "counts": {"objects": len(objects), "relations": len(relations)},
        }
    if "constraints" in requested:
        constraints = _read_constraints(reader)
        sections["constraints"] = {
            "items": constraints,
            "count": len(constraints),
            "status_counts": stats["constraint_status"],
            "type_counts": _counts_by_value(constraints, "constraint_type"),
        }
    if "validation" in requested:
        sections["validation"] = validation
    if "views" in requested:
        views = _read_views(reader)
        sections["views"] = {"count": len(views), "items": views}
    if "vlm_findings" in requested:
        findings = _read_vlm_findings(reader)
        sections["vlm_findings"] = {
            "count": len(findings),
            "items": findings,
            "status_counts": stats["finding_status"],
        }
    return sections


def _read_ir(reader: IRReader, profile: str, requested: list[str], limits: dict, warnings: list[str],
             *, rescan: bool) -> dict:
    ctx = reader.ctx
    validation = reader.validation("validation" in requested) or _default_validation()
    stats = reader.statistics(validation)
    counts = stats["counts"]
    drawing = to_dict(
        DrawingOverviewIR(
            name=ctx.drawing_name,
            path=ctx.drawing_path,
            units="unknown",
            extents=stats["extents"],
            counts=counts,
        )
    )
    page: dict = {}
    entities: list[dict] = []
    include_raw = limits["include_raw"] and "entities" in requested
    if "entities" in requested or "topology" in requested:
        entities, page = reader.entity_page(
            limits["entity_limit"], limits["entity_offset"], include_raw, counts["entities"]
        )
        if page["truncated"]:
            label = "Entity" if "entities" in requested else "Topology summary"
            warnings.append(f"{label} page truncated to {page['count']} of {page['total']} matching entities.")
    quality = _build_quality(stats, validation, page, include_entities="entities" in requested)
    scan = reader.scan_state()
    if scan:
        # Report reuse for this read only. The persisted receipt describes the native scan.
        scan["cache_hit"] = bool(not rescan and scan.get("complete") and not scan.get("stale"))
    quality["coverage"]["scan"] = scan
    if scan and not scan.get("complete"):
        quality["scan_state"] = "scanned_with_gaps"
        _unique_append(quality["recommended_next_tools"], "scan_all_entities")
        warnings.append("Model space was only partially scanned or changed. Rescan before validation.")

    payload = {}
    if "overview" in requested:
        payload["overview"] = {
            "entity_type_counts": reader.distribution("type"),
            "layer_entity_counts": dict(sorted(reader.distribution("layer").items())),
            "artifact_counts": counts,
            "recommended_next_tools": quality["recommended_next_tools"],
        }
    if "entities" in requested:
        payload["entities"] = _entity_section(reader, entities, page, include_raw, validation)
    if "topology" in requested:
        payload["topology"] = _topology_section(
            reader,
            counts,
            entities,
            page,
            limits["topology_limit"],
            limits["primitive_offset"],
            limits["relation_offset"],
            warnings,
        )
    payload.update(_detail_sections(reader, requested, stats, validation))
    if "quality" in requested:
        payload["quality"] = quality
    manifest = to_dict(
        CadIRManifest(
            profile=profile,
            sections=requested,
            counts=counts,
            limits=limits,
            warnings=warnings,
        )
    )
    # All nested sections are already plain data. Avoid asdict's recursive deep copy.
    return vars(
        DrawingIRV2(
            schema_version=CAD_IR_SCHEMA_VERSION,
            generated_at=now_iso(),
            manifest=manifest,
            drawing=drawing,
            quality=quality,
            sections=payload,
        )
    )


def build_drawing_ir(
    rescan: bool = False,
    database: Optional[CADDatabase] = None,
    profile: str = "full",
    sections: Optional[Any] = None,
    entity_limit: int | None = None,
    include_raw: bool = False,
    *,
    entity_offset: int = 0,
    handles: Sequence[str] | None = None,
    layer: str | None = None,
    bbox: Sequence[float] | None = None,
    topology_limit: int | None = None,
    primitive_offset: int = 0,
    relation_offset: int = 0,
    _file_export: bool = False,
) -> Dict[str, Any]:
    """Build a scoped snapshot. Filters apply to entity and topology pages, never to drawing totals."""
    if profile not in ("agent", "full"):
        raise ValueError("CAD-IR profile must be 'agent' or 'full'.")
    if sections is None and profile == "agent":
        sections = AGENT_SECTIONS
    requested, warnings = _normalize_sections(sections)
    if entity_limit is None:
        entity_limit = AGENT_ENTITY_LIMIT if profile == "agent" else DEFAULT_ENTITY_LIMIT
    if topology_limit is None and not _file_export:
        topology_limit = entity_limit
    if not 0 <= entity_limit <= MAX_ENTITY_LIMIT or (
        topology_limit is not None and not 0 <= topology_limit <= MAX_ENTITY_LIMIT
    ):
        raise ValueError(f"Page limits must be between 0 and {MAX_ENTITY_LIMIT}.")
    if min(entity_offset, primitive_offset, relation_offset) < 0:
        raise ValueError("Page offsets must be non-negative.")
    predicate = entity_predicate(handles, layer, bbox)
    limits = {
        "entity_limit": entity_limit,
        "entity_offset": entity_offset,
        "max_entity_limit": MAX_ENTITY_LIMIT,
        "include_raw": include_raw,
        "topology_limit": topology_limit,
        "primitive_offset": primitive_offset,
        "relation_offset": relation_offset,
        "layer": layer,
        "handle_count": len(handles) if handles is not None else None,
        "bbox": bbox,
    }
    db = get_db(database)
    ensure_understanding_schema(db)
    scan_message = _maybe_rescan(rescan, "topology" in requested)
    if scan_message:
        warnings.append(f"Rescan completed before building CAD-IR: {scan_message}")
    with db._conn() as conn:
        return _read_ir(IRReader(conn, db.get_context(), predicate), profile, requested, limits, warnings, rescan=rescan)


def get_cached_drawing_ir(database: Optional[CADDatabase] = None) -> Dict[str, Any]:
    return build_drawing_ir(rescan=False, database=database, profile="agent")


def export_drawing_ir(
    filepath: str,
    rescan: bool = False,
    database: Optional[CADDatabase] = None,
    profile: str = "full",
    sections: Optional[Any] = None,
    entity_limit: int = MAX_ENTITY_LIMIT,
    include_raw: bool = False,
    *,
    handles: Sequence[str] | None = None,
    layer: str | None = None,
    bbox: Sequence[float] | None = None,
    entity_offset: int = 0,
    topology_limit: int | None = None,
    primitive_offset: int = 0,
    relation_offset: int = 0,
    expected_scan_id: str | None = None,
) -> Dict[str, Any]:
    """Write a JSON page atomically. Optionally pin the scan across multiple exports."""
    target = Path(filepath).expanduser().absolute()
    if target.suffix.lower() != ".json":
        raise ValueError("CAD-IR export requires a .json destination.")
    if expected_scan_id is not None and (not expected_scan_id.strip() or rescan):
        raise ValueError("Use a nonempty expected_scan_id with rescan=false.")
    drawing_ir = build_drawing_ir(
        rescan=rescan,
        database=database,
        profile=profile,
        sections=sections,
        entity_limit=entity_limit,
        include_raw=include_raw,
        handles=handles,
        layer=layer,
        bbox=bbox,
        entity_offset=entity_offset,
        topology_limit=topology_limit,
        primitive_offset=primitive_offset,
        relation_offset=relation_offset,
        _file_export=True,
    )
    # Use the scan from the same SQLite read transaction as the exported rows.
    scan = drawing_ir["quality"]["coverage"]["scan"]
    if expected_scan_id is not None and (
        scan.get("scan_id") != expected_scan_id or not scan.get("complete") or scan.get("stale")
    ):
        raise ValueError("The expected scan is missing, incomplete or stale. Check the drawing and restart the export.")
    payload = drawing_ir["sections"]
    pages = dict(payload.get("topology", {}).get("pages", {}))
    if "entities" in payload:
        pages["entities"] = {k: v for k, v in payload["entities"].items() if k not in {"items", "include_raw"}}
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = NamedTemporaryFile(dir=target.parent, suffix=".tmp", mode="w", encoding="utf-8", delete=False)
    try:
        with temporary as stream:
            json.dump(drawing_ir, stream, ensure_ascii=False, allow_nan=False, default=str, separators=(",", ":"))
        Path(temporary.name).replace(target)
    finally:
        Path(temporary.name).unlink(missing_ok=True)
    return {
        "filepath": str(target),
        "size_bytes": target.stat().st_size,
        "schema_version": drawing_ir["schema_version"],
        "manifest": drawing_ir["manifest"],
        "scan": scan,
        "pages": pages,
    }


def render_ir_summary(ir: dict) -> str:
    """A text fallback for clients that cannot display structured tool results."""
    drawing = ir["drawing"]
    sections = ir["sections"]
    lines = [
        f"{ir['schema_version']} {drawing['name']} | {drawing['counts']['entities']} cached entities"
        f" | {ir['quality']['scan_state']} | sections: {', '.join(sections)}"
    ]
    if overview := sections.get("overview"):
        lines.append("Types: " + json.dumps(overview["entity_type_counts"], ensure_ascii=False))
    if page := sections.get("entities"):
        lines.append(f"Entities {page['count']}/{page['total']} | next entity_offset={page['next_offset']}")
        lines.extend(f"{row['handle']} {row['entity_type']} @ {row['layer']}" for row in page["items"][:50])
    if topology := sections.get("topology"):
        for label, page in topology["pages"].items():
            key = {"summary_entities": "entity", "primitives": "primitive", "relations": "relation"}[label]
            lines.append(f"{label} {page['count']}/{page['total']} | next {key}_offset={page['next_offset']}")
    lines.extend(ir["manifest"]["warnings"])
    lines.append("See structuredContent.result.data.drawing_ir for this page or export_drawing_ir for JSON.")
    return "\n".join(lines)


__all__ = ["build_drawing_ir", "get_cached_drawing_ir", "export_drawing_ir", "render_ir_summary"]
