"""Dimension annotation to geometry binding over scanned CAD metadata."""

from __future__ import annotations

import heapq
import json
import math
import re
import sqlite3
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from src.cad_database import CADDatabase

from .common import (
    bbox_area,
    bbox_center,
    bbox_dict,
    bbox_from_row,
    circle_center_radius,
    decode_json,
    entity_geometry,
    entity_text,
    entity_type,
    get_db,
    line_length,
    line_points,
    point3,
    point_distance,
)
from .result import ToolResult, error_result, ok_result


def _float(value: Any) -> Optional[float]:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except Exception:
        return None


def _numeric_from_text(value: Any) -> Optional[float]:
    text = str(value or "").strip()
    if not text:
        return None
    # Repeated-feature annotations such as 4×%%c37 describe four Ø37 holes;
    # the leading quantity is not the dimension's expected value.
    text = re.sub(r"^\s*\d+\s*[x×]\s*", "", text, flags=re.IGNORECASE)
    normalized = (
        text.replace("%%c", "").replace("%%C", "").replace("Ø", "").replace("ø", "").replace("R", "").replace("r", "")
    )
    match = re.search(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)", normalized)
    return _float(match.group(0)) if match else None


def _first_value(*sources: Dict[str, Any], keys: List[str]) -> Any:
    for source in sources:
        for key in keys:
            if isinstance(source, dict) and source.get(key) is not None:
                return source.get(key)
    return None


def _dimension_kind(entity: Dict[str, Any], geometry: Dict[str, Any], properties: Dict[str, Any]) -> str:
    tokens = " ".join(
        [
            entity_type(entity),
            entity_text(entity),
            str(geometry.get("dimension_type") or geometry.get("dim_type") or ""),
            str(properties.get("dimension_type") or properties.get("dim_type") or ""),
            str(entity.get("name") or ""),
        ]
    ).lower()
    if "diametric" in tokens or "diameter" in tokens or "acdbdiametric" in tokens:
        return "diametric"
    if "radial" in tokens or "radius" in tokens or "acdbradial" in tokens:
        return "radial"
    if "angular" in tokens:
        return "angular"
    if "ordinate" in tokens:
        return "ordinate"
    if "aligned" in tokens:
        return "aligned"
    if "linear" in tokens or "rotated" in tokens or "dimension" in tokens:
        return "linear"
    return "unknown"


def _measurement(entity: Dict[str, Any], geometry: Dict[str, Any], properties: Dict[str, Any]) -> Optional[float]:
    # Only native numeric measurement fields are authoritative. In particular,
    # entity_text() contains handles, names, and layers and must never be parsed
    # as a dimension value.
    for key in ("measurement", "actual_measurement"):
        value = _first_value(geometry, properties, entity, keys=[key])
        number = _float(value)
        if number is not None and math.isfinite(number):
            return number
    return None


def _linear_scale_factor(geometry: Dict[str, Any], properties: Dict[str, Any]) -> float:
    value = _first_value(
        geometry,
        properties,
        keys=["linear_scale_factor", "LinearScaleFactor", "dimlfac", "DIMLFAC"],
    )
    factor = _float(value)
    return factor if factor is not None and math.isfinite(factor) and factor > 0 else 1.0


def _dimension_points(geometry: Dict[str, Any], properties: Dict[str, Any]) -> Dict[str, Any]:
    point_keys = {
        "extension_line_1_point": [
            "extension_line_1_point",
            "xline1_point",
            "x_line_1_point",
            "definition_point_1",
            "def_point_1",
            "point1",
        ],
        "extension_line_2_point": [
            "extension_line_2_point",
            "xline2_point",
            "x_line_2_point",
            "definition_point_2",
            "def_point_2",
            "point2",
        ],
        "dimension_line_point": [
            "dimension_line_point",
            "dim_line_point",
            "text_position",
            "text_midpoint",
            "location",
        ],
        "center": ["center", "center_point"],
        "chord_point": ["chord_point", "arc_point"],
    }
    result: Dict[str, Any] = {}
    for name, keys in point_keys.items():
        raw = _first_value(geometry, properties, keys=keys)
        point = point3(raw)
        if point:
            result[name] = point
    raw_points = _first_value(geometry, properties, keys=["definition_points", "points"])
    if isinstance(raw_points, (list, tuple)):
        result["definition_points"] = [point for point in (point3(value) for value in raw_points) if point]
    return result


def extract_dimension_geometry(entity: Dict[str, Any]) -> Dict[str, Any]:
    geometry = entity_geometry(entity)
    properties = decode_json(entity.get("properties"))
    text_override = _first_value(
        geometry,
        properties,
        entity,
        keys=["text_override", "dimension_text", "text", "text_string", "TextOverride"],
    )
    text_value = _numeric_from_text(text_override)
    measurement = _measurement(entity, geometry, properties)
    dimension_type = _dimension_kind(entity, geometry, properties)
    bbox = bbox_from_row(entity)
    associated = _first_value(
        geometry,
        properties,
        keys=["associated_handles", "associative_handles", "target_handles", "measurement_handles"],
    )
    if not isinstance(associated, list):
        associated = []
    scale_factor = _linear_scale_factor(geometry, properties)
    text_position = _first_value(geometry, properties, keys=["text_position", "TextPosition"])
    style_name = _first_value(geometry, properties, entity, keys=["style_name", "StyleName"])
    return {
        "dimension_handle": str(entity.get("handle")),
        "dimension_type": dimension_type,
        "measurement": measurement,
        "measurement_status": "known" if measurement is not None else "unknown",
        "linear_scale_factor": scale_factor,
        "style_name": str(style_name) if style_name is not None else None,
        "text_position": point3(text_position),
        "text_value": text_value,
        "text_override": str(text_override) if text_override is not None else None,
        "points": _dimension_points(geometry, properties),
        "associated_handles": [str(handle) for handle in associated],
        "bbox": bbox_dict(bbox),
        "raw_geometry": geometry,
        "raw_properties": properties,
    }


def _score_value(expected: Optional[float], actual: Optional[float], tolerance: float) -> Tuple[float, Dict[str, Any]]:
    if expected is None or actual is None:
        return 0.25, {"reason": "missing expected or actual measurement"}
    delta = abs(float(expected) - float(actual))
    scale = max(abs(float(expected)), abs(float(actual)), 1.0)
    if delta <= tolerance:
        return 1.0, {"delta": delta, "tolerance": tolerance, "reason": "within tolerance"}
    ratio = max(0.0, 1.0 - delta / max(scale, tolerance * 10.0))
    return min(0.85, ratio), {"delta": delta, "tolerance": tolerance, "reason": "value mismatch"}


@dataclass(slots=True)
class _Target:
    """Per-entity geometry shared by dimensions within one read snapshot."""

    handle: str
    entity_type: str
    kind: str
    measure: float
    bbox_center: tuple[float, float] | None
    scale: float
    center: list[float] | None = None
    endpoints: tuple[list[float], list[float]] | None = None


def _prepare_target(entity: dict, circular: bool) -> _Target | None:
    entity["geometry"] = decode_json(entity["geometry"])
    center, endpoints = None, None
    if circular:
        circle = circle_center_radius(entity)
        if not circle:
            return None
        center, value = circle
        kind = "circle" if "circle" in entity_type(entity) else "arc"
    else:
        value = line_length(entity)
        if value is None:
            return None
        endpoints = line_points(entity)
        kind = "line"
    bbox = bbox_from_row(entity)
    return _Target(
        entity["handle"],
        entity["type"],
        kind,
        value,
        bbox_center(bbox),
        max(math.sqrt(bbox_area(bbox)), 1.0),
        center,
        endpoints,
    )


def _score_bbox_nearness(dimension: dict, target: _Target) -> Tuple[float, Dict[str, Any]]:
    dim_bbox_raw = dimension.get("bbox") or {}
    dim_center = dim_bbox_raw.get("center") if isinstance(dim_bbox_raw, dict) else None
    ent_center = target.bbox_center
    if not dim_center or not ent_center:
        return 0.35, {"reason": "bbox center unavailable"}
    drawing_scale = target.scale
    distance = point_distance(dim_center, ent_center)
    score = max(0.0, 1.0 - distance / (drawing_scale * 12.0))
    return score, {"center_distance": distance, "scale": drawing_scale}


def _score_extension_points(dimension: dict, target: _Target) -> Tuple[float, Dict[str, Any]]:
    points = dimension.get("points", {})
    p1 = points.get("extension_line_1_point")
    p2 = points.get("extension_line_2_point")
    line = target.endpoints
    if not p1 or not p2 or not line:
        return 0.35, {"reason": "dimension extension points or line endpoints unavailable"}
    a, b = line
    direct = point_distance(p1, a) + point_distance(p2, b)
    swapped = point_distance(p1, b) + point_distance(p2, a)
    best = min(direct, swapped)
    scale = max(point_distance(a, b), 1.0)
    return max(0.0, 1.0 - best / (scale * 2.0)), {"endpoint_distance_sum": best}


def _candidate_for_circle(dimension: dict, target: _Target, tolerance: float, associated: bool) -> dict:
    handle, center, radius = target.handle, target.center, target.measure
    drawing_actual = radius * 2.0 if dimension["dimension_type"] == "diametric" else radius
    scale_factor = float(dimension.get("linear_scale_factor") or 1.0)
    actual = drawing_actual * scale_factor
    expected = dimension.get("text_value") if dimension.get("text_value") is not None else dimension.get("measurement")
    if dimension["dimension_type"] == "radial" and expected is not None:
        scaled_radius = radius * scale_factor
        scaled_diameter = radius * 2.0 * scale_factor
        if abs(expected - scaled_diameter) < abs(expected - scaled_radius):
            # Some radial dimensions expose diameter as their displayed value.
            drawing_actual = radius * 2.0
            actual = scaled_diameter
    value_score, value_evidence = _score_value(expected, actual, tolerance)
    near_score, near_evidence = _score_bbox_nearness(dimension, target)
    points = dimension.get("points", {})
    definition_scores: List[float] = []
    dimension_center = points.get("center")
    chord = points.get("chord_point")
    if dimension_center:
        center_distance = point_distance(dimension_center, center)
        definition_scores.append(max(0.0, 1.0 - center_distance / max(radius, 1.0)))
    if chord:
        chord_distance = abs(point_distance(chord, center) - radius)
        definition_scores.append(max(0.0, 1.0 - chord_distance / max(radius, 1.0)))
    definition_score = sum(definition_scores) / len(definition_scores) if definition_scores else 0.35
    score = min(1.0, 0.55 * value_score + 0.25 * definition_score + 0.20 * near_score)
    if associated:
        score = 1.0
    return {
        "handle": handle,
        "primitive_key": None,
        "target_kind": target.kind,
        "actual": actual,
        "drawing_actual": drawing_actual,
        "linear_scale_factor": scale_factor,
        "expected": expected,
        "score": round(score, 4),
        "evidence": {
            "entity_type": target.entity_type,
            "radius": radius,
            "value_score": value_score,
            "value_evidence": value_evidence,
            "definition_point_score": definition_score,
            "spatial_score": near_score,
            "spatial_evidence": near_evidence,
            "associated_handle": associated,
            "linear_scale_factor": scale_factor,
        },
    }


def _candidate_for_line(dimension: dict, target: _Target, tolerance: float, associated: bool) -> dict:
    handle, length = target.handle, target.measure
    expected = dimension.get("text_value") if dimension.get("text_value") is not None else dimension.get("measurement")
    scale_factor = float(dimension.get("linear_scale_factor") or 1.0)
    actual = length * scale_factor
    value_score, value_evidence = _score_value(expected, actual, tolerance)
    endpoint_score, endpoint_evidence = _score_extension_points(dimension, target)
    near_score, near_evidence = _score_bbox_nearness(dimension, target)
    score = min(1.0, 0.47 * value_score + 0.38 * endpoint_score + 0.15 * near_score)
    if associated:
        score = 1.0
    return {
        "handle": handle,
        "primitive_key": None,
        "target_kind": "line",
        "actual": actual,
        "drawing_actual": length,
        "linear_scale_factor": scale_factor,
        "expected": expected,
        "score": round(score, 4),
        "evidence": {
            "entity_type": target.entity_type,
            "length": length,
            "value_score": value_score,
            "value_evidence": value_evidence,
            "extension_point_score": endpoint_score,
            "extension_point_evidence": endpoint_evidence,
            "spatial_score": near_score,
            "spatial_evidence": near_evidence,
            "associated_handle": associated,
            "linear_scale_factor": scale_factor,
        },
    }


_CIRCULAR = {"radial", "diametric"}
_LINEAR = {"linear", "aligned", "unknown"}
_ENTITY_KIND = "COALESCE(NULLIF(e.type, ''), e.name)"
_COLUMNS = """e.native_handle AS handle, e.type, e.name, e.geometry,
              e.bbox_min_x, e.bbox_min_y, e.bbox_max_x, e.bbox_max_y"""


def _load_targets(conn, scope, params, dimensions, *, circular: bool, exclude: str | None) -> dict[str, _Target]:
    """Use the handle index when every dimension has at least one usable association."""
    kinds = _CIRCULAR if circular else _LINEAR
    groups = [d["associated_handles"] for d in dimensions if d["dimension_type"] in kinds]
    if not groups:
        return {}
    condition = (
        f"({_ENTITY_KIND} LIKE '%circle%' OR {_ENTITY_KIND} LIKE '%arc%')"
        if circular
        else f"{_ENTITY_KIND} LIKE '%line%'"
    )
    query = f"""SELECT {_COLUMNS} FROM cad_entities e
                WHERE {scope} AND {condition} AND {_ENTITY_KIND} NOT LIKE '%dimension%'"""

    def read(handles=None):
        sql, args = query, params
        if handles is not None:
            sql += " AND e.native_handle IN (SELECT value FROM json_each(?))"
            args = (*params, json.dumps(handles))
        targets = {}
        for row in conn.execute(sql + " ORDER BY e.native_handle", args):
            if row["handle"] != exclude:
                target = _prepare_target(dict(row), circular)
                if target is not None:
                    targets[target.handle] = target
        return targets

    if all(groups):
        selected = read(sorted({h for group in groups for h in group}))
        if all(any(h in selected for h in group) for group in groups):
            return selected
    # Missing, wrong-kind and geometrically invalid associations require a
    # full fallback for their family, even if other dimensions were resolved.
    return read()


def _rank_candidates(dimension: dict, circles: dict, lines: dict, tolerance: float) -> tuple[list[dict], int]:
    """Stable ties follow native handle order, regardless of association list order."""
    kind = dimension["dimension_type"]
    if kind in _CIRCULAR:
        pool, score = circles, _candidate_for_circle
    elif kind in _LINEAR:
        pool, score = lines, _candidate_for_line
    else:
        return [], 0
    associated = sorted({h for h in dimension["associated_handles"] if h in pool})
    handles = associated or pool.keys()
    candidates = (score(dimension, pool[h], tolerance, bool(associated)) for h in handles)
    return heapq.nlargest(10, candidates, key=lambda row: row["score"]), len(handles)


def _bind_one(dimension: dict, circles: dict, lines: dict, tolerance: float) -> dict:
    candidates, count = _rank_candidates(dimension, circles, lines, tolerance)
    best = candidates[0] if candidates else None
    second = candidates[1] if len(candidates) > 1 else None
    status = "unbound"
    confidence = 0.0
    warnings: List[str] = []
    if best:
        confidence = float(best.get("score") or 0.0)
        if confidence >= 0.64 and (not second or confidence - float(second.get("score") or 0.0) >= 0.08):
            status = "bound"
        elif confidence >= 0.45:
            status = "ambiguous"
            warnings.append("Multiple plausible geometry targets have similar scores.")
        else:
            status = "unbound"
    else:
        warnings.append("No plausible geometry target was found for this dimension.")
    result = {
        **dimension,
        "candidate_targets": candidates,
        "best_target": best,
        "status": status,
        "confidence": round(confidence, 4),
        "warnings": warnings,
        "evidence": {
            "candidate_count": count,
            "binding_rule": "native association > definition points > scaled measurement > spatial evidence",
            "tolerance": tolerance,
        },
    }
    return result


def _attach_primitive_keys(
    conn: sqlite3.Connection,
    scope: str,
    params: tuple,
    bindings: list[dict],
) -> None:
    targets = {item["handle"]: item["target_kind"] for result in bindings for item in result["candidate_targets"]}
    if not targets:
        return
    rows = conn.execute(
        f"""SELECT e.native_handle, p.primitive_key, p.primitive_type, p.role
            FROM cad_entities e JOIN cad_geometry_primitives p ON p.entity_handle=e.handle
            WHERE {scope} AND e.native_handle IN (SELECT value FROM json_each(?))
            ORDER BY e.native_handle, p.primitive_type, p.sequence_index, p.primitive_key""",
        (*params, json.dumps(list(targets))),
    )
    keys = {}
    for handle, key, kind, role in rows:
        preferred = ("line", "edge", "segment") if targets[handle] == "line" else ("curve", "circle", "arc")
        if kind in preferred or role in preferred:
            keys.setdefault(handle, key)
    for result in bindings:
        for item in result["candidate_targets"]:
            item["primitive_key"] = keys.get(item["handle"])


def bind_dimensions_data(
    database: CADDatabase,
    tolerance: float = 1e-3,
    *,
    handle: str | None = None,
) -> list[dict]:
    """Read geometry and the selected candidates' primitive keys in one SQLite snapshot."""
    scope, params = database._entity_scope_clause("e")
    with database._conn() as conn:
        conn.execute("BEGIN")
        selection = f"{_ENTITY_KIND} LIKE '%dimension%'" if handle is None else "e.native_handle=?"
        rows = conn.execute(
            f"""SELECT {_COLUMNS}, e.layer, e.properties
                FROM cad_entities e WHERE {scope} AND {selection} ORDER BY e.native_handle""",
            params if handle is None else (*params, handle),
        )
        dimensions = []
        for row in rows:
            entity = dict(row)
            entity["geometry"] = decode_json(entity["geometry"])
            entity["properties"] = decode_json(entity["properties"])
            dimensions.append(extract_dimension_geometry(entity))
        circles = _load_targets(conn, scope, params, dimensions, circular=True, exclude=handle)
        lines = _load_targets(conn, scope, params, dimensions, circular=False, exclude=handle)
        bindings = [_bind_one(dimension, circles, lines, tolerance) for dimension in dimensions]
        _attach_primitive_keys(conn, scope, params, bindings)
    return bindings


def bind_dimension_to_geometry_data(
    handle: str, database: Optional[CADDatabase] = None, tolerance: float = 1e-3
) -> Dict[str, Any]:
    bindings = bind_dimensions_data(get_db(database), tolerance, handle=handle)
    if bindings:
        return bindings[0]
    return {
        "dimension_handle": handle,
        "dimension_type": "unknown",
        "measurement": None,
        "text_value": None,
        "text_override": None,
        "candidate_targets": [],
        "best_target": None,
        "status": "unbound",
        "confidence": 0.0,
        "evidence": {"reason": "dimension entity not found"},
    }


def bind_dimension_to_geometry(
    handle: str, database: Optional[CADDatabase] = None, tolerance: float = 1e-3
) -> ToolResult:
    result = bind_dimension_to_geometry_data(handle, database=database, tolerance=tolerance)
    ok = result.get("status") in {"bound", "ambiguous", "unbound"}
    handles = [handle]
    best = result.get("best_target") or {}
    if best.get("handle"):
        handles.append(str(best["handle"]))
    if not ok:
        return error_result(
            f"Could not bind dimension {handle}.",
            data={"binding": result},
            warnings=result.get("warnings", []),
        )
    return ok_result(
        f"Dimension {handle} binding status: {result.get('status')}.",
        data={"binding": result},
        handles=sorted(set(handles)),
        warnings=result.get("warnings", []),
        next_tools=["extract_drawing_constraints", "validate_geometry", "explain_entity"],
    )


def bind_all_dimensions(database: Optional[CADDatabase] = None, tolerance: float = 1e-3) -> ToolResult:
    db = get_db(database)
    bindings = bind_dimensions_data(db, tolerance)
    counts: Dict[str, int] = {}
    for binding in bindings:
        status = str(binding.get("status") or "unknown")
        counts[status] = counts.get(status, 0) + 1
    handles = sorted(
        {str(binding.get("dimension_handle")) for binding in bindings if binding.get("dimension_handle")}
        | {
            str((binding.get("best_target") or {}).get("handle"))
            for binding in bindings
            if (binding.get("best_target") or {}).get("handle")
        }
    )
    return ok_result(
        f"Bound {len(bindings)} dimension annotations.",
        data={"bindings": bindings, "status_counts": counts},
        handles=handles,
        warnings=["Ambiguous dimensions remain unknown during constraint checks."],
        next_tools=["extract_drawing_constraints", "check_drawing_constraints", "validate_geometry"],
    )
