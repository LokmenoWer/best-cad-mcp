"""Dimension annotation to geometry binding over scanned CAD metadata."""

from __future__ import annotations

import hashlib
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
)
from .dimension_features import projected_span
from .plan_contract import finite_number, valid_feature_refs
from .result import ToolResult, error_result, ok_result


def _float(value: Any) -> Optional[float]:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except Exception:
        return None


_NUMBER = re.compile(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)")
_FEATURE_COUNT = re.compile(r"^\d+\s*[x×]\s*", re.IGNORECASE)
_RADIAL_PREFIX = re.compile(r"(%%c|[ø⌀∅r])\s*$", re.IGNORECASE)
_DIAMETER_ESCAPE = re.compile(r"\\U\+(?:00d8|00f8|2205|2300)", re.IGNORECASE)
_MTEXT_FORMAT = re.compile(r"\\[ACFHQWT][^;{}]*;", re.IGNORECASE)


def _override_value(value: Any) -> tuple[float | None, str | None]:
    """Keep the literal value and the quantity explicitly named by a callout."""
    text = str(value or "").strip()
    if not text or "<>" in text:
        # AutoCAD substitutes the live measurement. The other numbers can be
        # a tolerance, quantity or reference number, e.g. 4×<> ±0.1.
        return None, None
    # The ISO-25 display block in the DWG uses U+2205 for the diameter
    # symbol. Also accept escaped Unicode in legacy MTEXT and skip format
    # arguments (alignment, color, font, height, obliquing, width, tracking).
    if "\\" in text:
        text = _DIAMETER_ESCAPE.sub("∅", _MTEXT_FORMAT.sub("", text)).strip("{} ")
    text = _FEATURE_COUNT.sub("", text)
    number = _NUMBER.search(text)
    if not number:
        return None, None
    literal = float(number.group())
    if not math.isfinite(literal):
        return None, None
    prefix = _RADIAL_PREFIX.search(text, 0, number.start())
    if prefix and (prefix[1].lower() != "r" or not prefix.start() or not text[prefix.start() - 1].isalpha()):
        return literal, "radial" if prefix[1].lower() == "r" else "diametric"
    return literal, None


def _first_value(*sources: Dict[str, Any], keys: List[str]) -> Any:
    for source in sources:
        for key in keys:
            if isinstance(source, dict) and source.get(key) is not None:
                return source.get(key)
    return None


def _dimension_kind(entity: Dict[str, Any], geometry: Dict[str, Any], properties: Dict[str, Any]) -> str:
    # A layer name or text override cannot change a native radius into a diameter.
    native_kind = entity_type(entity)
    if "radialdimension" in native_kind:
        return "radial"
    if "diametricdimension" in native_kind:
        return "diametric"
    if "aligneddimension" in native_kind:
        return "aligned"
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
    text_value, text_kind = _override_value(text_override)
    measurement = _measurement(entity, geometry, properties)
    dimension_type = _dimension_kind(entity, geometry, properties)
    if measurement is None and dimension_type in _CIRCULAR and text_kind:
        # Only a text-only scan can take its measurement type from the label.
        dimension_type = text_kind
    convert_text = text_kind and dimension_type in _CIRCULAR and text_kind != dimension_type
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
        **({"text_value_type": text_kind} if convert_text else {}),
        "text_override": str(text_override) if text_override is not None else None,
        "points": _dimension_points(geometry, properties),
        "associated_handles": [str(handle) for handle in associated],
        "bbox": bbox_dict(bbox),
        "raw_geometry": geometry,
        "raw_properties": properties,
    }


_CIRCULAR = {"radial", "diametric"}
_LINEAR = {"linear", "aligned", "unknown"}
DEFAULT_SPAN_TOLERANCE = 1e-3
_MAX_CANDIDATES = 10
_SPATIAL_RANGE = 12.0
_MISSING_GEOMETRY_SCORE = 0.35
_CIRCLE_WEIGHTS = (0.55, 0.25, 0.20)
_LINE_WEIGHTS = (0.47, 0.38, 0.15)


def expected_dimension_value(dimension: dict) -> float | None:
    """Compare the literal override with geometry in the native measurement type."""
    value = dimension["text_value"]
    if value is None:
        return dimension["measurement"]
    text_kind = dimension.get("text_value_type")
    if text_kind and text_kind != dimension["dimension_type"]:
        value = value / 2 if text_kind == "diametric" else value * 2
        if not math.isfinite(value):
            return None
    return value


def _measurement_values(dimension: dict) -> tuple[float | None, float | None]:
    """Return the design value and the value used for candidate ranking."""
    measured = dimension["measurement"]
    expected = expected_dimension_value(dimension)
    if measured is not None and dimension["dimension_type"] in _CIRCULAR:
        return expected, measured
    return expected, expected


def _measurement_score(expected: float | None, actual: float, tolerance: float) -> float:
    if expected is None:
        return 0.25
    delta = abs(expected - actual)
    if delta <= tolerance:
        return 1.0
    return min(0.85, max(0.0, 1.0 - delta / max(abs(expected), abs(actual), 1.0, tolerance * 10.0)))


def _score_value(expected: Optional[float], actual: Optional[float], tolerance: float) -> Tuple[float, Dict[str, Any]]:
    if expected is None or actual is None:
        return 0.25, {"reason": "missing expected or actual measurement"}
    delta = abs(expected - actual)
    if delta <= tolerance:
        return 1.0, {"delta": delta, "tolerance": tolerance, "reason": "within tolerance"}
    return _measurement_score(expected, actual, tolerance), {
        "delta": delta,
        "tolerance": tolerance,
        "reason": "value mismatch",
    }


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
    influence: tuple[float, float, float, float] | None = None


def _influence(target: _Target) -> tuple[float, float, float, float] | None:
    """An envelope outside which all available spatial scores are zero."""
    if not target.bbox_center:
        return None
    x, y = target.bbox_center
    # A chord can contribute up to twice the radius from its center.
    # Line extensions can contribute within twice the span of either endpoint.
    # Manhattan distance upper-bounds that span without an extra square root.
    if target.center:
        points = (target.center,)
        radius = 2.0 * max(target.measure, 1.0)
    elif target.endpoints:
        points = target.endpoints
        radius = 2.0 * max(abs(points[0][0] - points[1][0]) + abs(points[0][1] - points[1][1]), 1.0)
    else:
        return None
    # Pad the union of the geometry and bbox ranges so that points at any
    # floating-point boundary still use the exact scoring functions.
    reach = max(target.scale * _SPATIAL_RANGE, radius)
    left, bottom, right, top = x, y, x, y
    for p in points:
        left, right = min(left, p[0]), max(right, p[0])
        bottom, top = min(bottom, p[1]), max(top, p[1])
    reach *= 2.0
    return left - reach, bottom - reach, right + reach, top + reach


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


def _spatial_score(distance: float, scale: float) -> float:
    return max(0.0, 1.0 - distance / (scale * _SPATIAL_RANGE))


def _score_bbox_nearness(dimension: dict, target: _Target) -> Tuple[float, Dict[str, Any]]:
    dim_bbox_raw = dimension.get("bbox") or {}
    dim_center = dim_bbox_raw.get("center") if isinstance(dim_bbox_raw, dict) else None
    ent_center = target.bbox_center
    if not dim_center or not ent_center:
        return _MISSING_GEOMETRY_SCORE, {"reason": "bbox center unavailable"}
    drawing_scale = target.scale
    distance = _distance_xy(dim_center, ent_center)
    score = _spatial_score(distance, drawing_scale)
    return score, {"center_distance": distance, "scale": drawing_scale}


def _distance_xy(a, b) -> float:
    # point3 and bbox_center have already converted the scan data to floats.
    # Retain the same arithmetic as point_distance at rounding boundaries.
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2)


def _circle_alignment(center, chord, target: _Target) -> float:
    if center is None and chord is None:
        return _MISSING_GEOMETRY_SCORE
    scale = max(target.measure, 1.0)
    total = 0.0
    if center is not None:
        total = max(0.0, 1.0 - _distance_xy(center, target.center) / scale)
    if chord is not None:
        gap = abs(_distance_xy(chord, target.center) - target.measure)
        total += max(0.0, 1.0 - gap / scale)
    return total / 2.0 if center is not None and chord is not None else total


def _extension_error(p1, p2, line) -> float | None:
    if p1 is None or p2 is None or line is None:
        return None
    a, b = line
    direct = _distance_xy(p1, a) + _distance_xy(p2, b)
    swapped = _distance_xy(p1, b) + _distance_xy(p2, a)
    return min(direct, swapped)


def _extension_score(error: float | None, target: _Target) -> float:
    if error is None:
        return _MISSING_GEOMETRY_SCORE
    return max(0.0, 1.0 - error / (max(_distance_xy(*target.endpoints), 1.0) * 2.0))


def _weighted(weights, value, alignment, near):
    return min(1.0, weights[0] * value + weights[1] * alignment + weights[2] * near)


def _candidate_for_circle(dimension: dict, target: _Target, tolerance: float, associated: bool) -> dict:
    handle, radius = target.handle, target.measure
    drawing_actual = radius * 2.0 if dimension["dimension_type"] == "diametric" else radius
    scale_factor = float(dimension.get("linear_scale_factor") or 1.0)
    actual = drawing_actual * scale_factor
    expected, ranked = _measurement_values(dimension)
    value_score, value_evidence = _score_value(ranked, actual, tolerance)
    if dimension["measurement"] is not None and expected != ranked:
        value_evidence.update(source="measurement", measurement=ranked, text_value=dimension["text_value"])
    near_score, near_evidence = _score_bbox_nearness(dimension, target)
    points = dimension.get("points", {})
    definition_score = _circle_alignment(points.get("center"), points.get("chord_point"), target)
    score = _weighted(_CIRCLE_WEIGHTS, value_score, definition_score, near_score)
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
    expected, ranked = _measurement_values(dimension)
    scale_factor = float(dimension.get("linear_scale_factor") or 1.0)
    actual = length * scale_factor
    value_score, value_evidence = _score_value(ranked, actual, tolerance)
    points = dimension["points"]
    error = _extension_error(
        points.get("extension_line_1_point"), points.get("extension_line_2_point"), target.endpoints
    )
    endpoint_score = _extension_score(error, target)
    endpoint_evidence = (
        {"endpoint_distance_sum": error}
        if error is not None
        else {"reason": "dimension extension points or line endpoints unavailable"}
    )
    near_score, near_evidence = _score_bbox_nearness(dimension, target)
    score = _weighted(_LINE_WEIGHTS, value_score, endpoint_score, near_score)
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
    targets = read()
    if len(targets) > _MAX_CANDIDATES and len(groups) > 1:
        for target in targets.values():
            target.influence = _influence(target)
    return targets


def _shortlist(dimension: dict, targets, tolerance: float) -> list[_Target]:
    """Select by rounded score and native order. Build evidence only for the returned candidates."""
    kind = dimension["dimension_type"]
    circular, diameter = kind in _CIRCULAR, kind == "diametric"
    points = dimension["points"]
    center, chord = points.get("center"), points.get("chord_point")
    p1, p2 = points.get("extension_line_1_point"), points.get("extension_line_2_point")
    anchor = (dimension["bbox"] or {}).get("center")
    scale = dimension["linear_scale_factor"]
    _, ranked = _measurement_values(dimension)

    value_weight, alignment_weight, near_weight = _CIRCLE_WEIGHTS if circular else _LINE_WEIGHTS
    has_points = bool(center or chord) if circular else bool(p1 and p2)
    max_alignment = alignment_weight if has_points else alignment_weight * _MISSING_GEOMETRY_SCORE
    max_near = near_weight if anchor else near_weight * _MISSING_GEOMETRY_SCORE
    anchors = (center, chord) if circular else (p1, p2)
    coords = [p for p in (*anchors, anchor) if p is not None]
    if coords:
        xs, ys = zip(*(p[:2] for p in coords))
        xmin, ymin, xmax, ymax = min(xs), min(ys), max(xs), max(ys)
    best = []
    cutoff = -1.0
    last = None
    for index, target in enumerate(targets):
        measure = target.measure
        # Reuse the measurement contribution for equal consecutive sizes.
        if index == 0 or measure != last:
            last = measure
            actual = (measure * 2.0 if diameter else measure) * scale
            base = value_weight * _measurement_score(ranked, actual, tolerance)
            upper = base + max_alignment
            outside = (base if has_points else upper) + (0.0 if anchor else max_near)
        # A later equal score cannot displace an earlier handle. All terms are
        # nonnegative and the bounds use the same operation order as the final score.
        if upper + max_near <= cutoff:
            continue
        box = target.influence
        if not coords or (box and (box[0] > xmax or box[2] < xmin or box[1] > ymax or box[3] < ymin)):
            score = outside
        else:
            if anchor and target.bbox_center:
                near = _spatial_score(_distance_xy(anchor, target.bbox_center), target.scale)
            else:
                near = _MISSING_GEOMETRY_SCORE
            spatial = near_weight * near
            if upper + spatial <= cutoff:
                continue
            if not has_points:
                score = upper + spatial
            else:
                if circular:
                    alignment = _circle_alignment(center, chord, target)
                else:
                    alignment = _extension_score(_extension_error(p1, p2, target.endpoints), target)
                score = base + alignment_weight * alignment + spatial
        if score <= cutoff:
            continue
        rounded = round(min(1.0, score), 4)
        if rounded <= cutoff:
            continue
        item = (rounded, -index, target)
        if len(best) < _MAX_CANDIDATES:
            heapq.heappush(best, item)
        else:
            heapq.heapreplace(best, item)
        if len(best) == _MAX_CANDIDATES:
            cutoff = best[0][0]
            if cutoff == 1.0:
                break
    return [target for _, _, target in sorted(best, reverse=True)]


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
    if associated:
        # Native associations all receive 1.0. Preserve their complete count.
        return [score(dimension, pool[h], tolerance, True) for h in associated[:_MAX_CANDIDATES]], len(associated)
    if len(pool) <= _MAX_CANDIDATES:
        candidates = [score(dimension, t, tolerance, False) for t in pool.values()]
        return sorted(candidates, key=lambda row: row["score"], reverse=True), len(pool)
    winners = _shortlist(dimension, pool.values(), tolerance)
    return [score(dimension, t, tolerance, False) for t in winners], len(pool)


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
            # An overall span can cross a construction line with similar length.
            # A score lead alone cannot override contradictory native endpoints.
            evidence = best["evidence"]
            point_error = evidence.get("extension_point_evidence", {}).get("endpoint_distance_sum")
            if (not evidence["associated_handle"] and point_error is not None
                    and point_error > 2 * tolerance):
                status = "ambiguous"
                warnings.append("Dimension extension points do not match the inferred line endpoints.")
        elif confidence >= 0.45:
            status = "ambiguous"
            if confidence < 0.64:
                warnings.append("Low confidence: the best geometry target scored below 0.64.")
            else:
                warnings.append("Multiple plausible geometry targets have similar scores.")
        else:
            status = "unbound"
            warnings.append("Low confidence: the best geometry target scored below 0.45.")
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


def _bind_features(dimension: dict, refs, entities: dict, tolerance: float) -> dict:
    """A declared span must stand on its own. Never substitute a nearby single edge."""
    evidence = {"binding_rule": "explicit projected feature span", "tolerance": tolerance, "candidate_count": 0}
    try:
        if dimension["dimension_type"] != "aligned":
            raise ValueError("Feature spans require an aligned dimension.")
        origins = [dimension["points"].get(f"extension_line_{i}_point") for i in (1, 2)]
        span = projected_span(origins, refs, entities, tolerance)
        if {h.upper() for h in dimension["associated_handles"]} - set(span["handles"]):
            raise ValueError("Native associations conflict with the declared features.")
        scale = _first_value(dimension["raw_geometry"], dimension["raw_properties"],
                             keys=["linear_scale_factor", "LinearScaleFactor", "dimlfac", "DIMLFAC"])
        if not finite_number(scale) or scale <= 0 or dimension["measurement"] is None:
            raise ValueError("Missing native Measurement or LinearScaleFactor for the span.")
        actual = span["drawing_actual"] * scale
        if not math.isfinite(actual) or abs(actual - dimension["measurement"]) > tolerance:
            raise ValueError("Native Measurement differs from the scaled feature span.")
    except ValueError as exc:
        return {**dimension, "feature_refs": refs, "candidate_targets": [], "best_target": None,
                "status": "unbound", "confidence": 0.0, "warnings": [str(exc)], "evidence": evidence}
    target = {
        "target_kind": "feature_span", "handles": span["handles"], "actual": actual,
        "drawing_actual": span["drawing_actual"], "linear_scale_factor": scale, "score": 1.0,
        "expected": expected_dimension_value(dimension),
        "evidence": {"points": span["points"], "axis": span["axis"]},
    }
    return {**dimension, "feature_refs": refs, "candidate_targets": [target], "best_target": target,
            "status": "bound", "confidence": 1.0, "warnings": [], "evidence": {**evidence, "candidate_count": 1}}


def target_handles(binding: dict) -> list[str]:
    best = binding.get("best_target") or {}
    return [best["handle"]] if best.get("handle") else best.get("handles", [])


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


class DimensionReferenceError(ValueError):
    """A supplied reference table cannot be checked against this scan."""


def _reference_table(feature_refs_by_handle, reference_snapshot) -> dict:
    if reference_snapshot is not None:
        if feature_refs_by_handle is not None:
            raise DimensionReferenceError("Supply either new feature_refs_by_handle or a saved reference_snapshot.")
        if (not isinstance(reference_snapshot, dict)
                or reference_snapshot.keys() != {"version", "fingerprint", "feature_refs_by_handle"}
                or type(reference_snapshot["version"]) is not int or reference_snapshot["version"] != 1
                or not isinstance(reference_snapshot["fingerprint"], str)):
            raise DimensionReferenceError("Invalid dimension reference snapshot. Expected version 1.")
        feature_refs_by_handle = reference_snapshot["feature_refs_by_handle"]
    if not isinstance(feature_refs_by_handle, dict) or not feature_refs_by_handle:
        raise DimensionReferenceError("Expected a nonempty table of dimension handles and feature references.")
    table = {}
    for handle, pair in feature_refs_by_handle.items():
        if not isinstance(handle, str) or not handle.isalnum() or handle.upper() in table:
            raise DimensionReferenceError(f"Invalid or repeated dimension handle: {handle}.")
        if not valid_feature_refs(pair):
            raise DimensionReferenceError(f"Dimension {handle} requires two ordered handle/snap pairs.")
        table[handle.upper()] = [{"handle": ref["handle"].upper(), "snap": ref["snap"]} for ref in pair]
    return table


def _reference_snapshot(conn, scope, params, table: dict) -> dict:
    """Pin picks and scanned model geometry, independent of path, workspace and title text."""
    digest = hashlib.sha256()

    def include(value):
        digest.update(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())
        digest.update(b"\n")

    include(table)
    rows = conn.execute(
        f"""SELECT e.native_handle, e.type, e.layer, e.geometry, e.properties
            FROM cad_entities e WHERE {scope} ORDER BY e.native_handle""", params,
    )
    for handle, kind, layer, geometry, properties in rows:
        if kind in ("AcDbText", "AcDbMText", "Text", "MText"):
            continue
        shape = entity_geometry({"geometry": geometry})
        # Session-only picks and planned anchors disappear on reopening. Native
        # dimension origins, measurement and DIMLFAC may also live in properties.
        props = {}
        if "dimension" in str(kind).lower():
            shape.pop("feature_refs", None)
            shape.pop("planned_dimension_line_point", None)
            props = decode_json(properties)
        include([handle, kind, layer, shape, props])
    return {"version": 1, "fingerprint": digest.hexdigest(), "feature_refs_by_handle": table}


def reference_error_result(exc: DimensionReferenceError) -> ToolResult:
    return error_result(
        str(exc), data={"error_code": "invalid_dimension_references"},
        next_tools=["scan_all_entities", "bind_all_dimensions"],
    )


def bind_dimensions_data(
    database: CADDatabase,
    tolerance: float = DEFAULT_SPAN_TOLERANCE,
    *,
    handle: str | None = None,
    require_dimension: bool = False,
    feature_refs: list[dict] | None = None,
    feature_refs_by_handle: dict | None = None,
    reference_snapshot: dict | None = None,
    snapshot_out: dict | None = None,
) -> list[dict]:
    """Read geometry and the selected candidates' primitive keys in one SQLite snapshot."""
    scope, params = database._entity_scope_clause("e")
    with database._conn() as conn:
        conn.execute("BEGIN")
        supplied = {}
        current = None
        state = None
        if feature_refs_by_handle is not None or reference_snapshot is not None:
            supplied = _reference_table(feature_refs_by_handle, reference_snapshot)
            state = database._read_scan_state(conn)
            # Legacy callers can still check freshly chosen pairs. Reusing or
            # exporting a snapshot needs proof of complete drawing coverage.
            if (state or reference_snapshot is not None) and (not state.get("complete") or state.get("stale")):
                raise DimensionReferenceError("Checking dimension references requires a complete, current scan.")
            if reference_snapshot is not None:
                current = _reference_snapshot(conn, scope, params, supplied)
                if current["fingerprint"] != reference_snapshot["fingerprint"]:
                    raise DimensionReferenceError("Dimension reference fingerprint mismatch. Review the drawing and picks.")
        selection = f"{_ENTITY_KIND} LIKE '%dimension%'" if handle is None else "e.native_handle=?"
        if require_dimension:
            # The public tool only accepts scanned annotations. Check the native
            # kind in the same snapshot as its candidates, before ranking them.
            selection += " AND e.type LIKE '%dimension%'"
        rows = conn.execute(
            f"""SELECT {_COLUMNS}, e.layer, e.properties
                FROM cad_entities e WHERE {scope} AND {selection} ORDER BY e.native_handle""",
            params if handle is None else (*params, handle),
        )
        dimensions = []
        aligned = set()
        for row in rows:
            entity = dict(row)
            if entity["type"] == "AcDbAlignedDimension":
                aligned.add(entity["handle"])
            entity["geometry"] = decode_json(entity["geometry"])
            entity["properties"] = decode_json(entity["properties"])
            dimensions.append(extract_dimension_geometry(entity))
        refs = {
            d["dimension_handle"]: d["raw_geometry"]["feature_refs"]
            for d in dimensions if "feature_refs" in d["raw_geometry"]
        }
        if handle and feature_refs is not None:
            refs[handle] = feature_refs
        if missing := supplied.keys() - aligned:
            raise DimensionReferenceError(f"Missing or non-aligned dimension handles: {', '.join(sorted(missing))}.")
        refs.update(supplied)
        inferred = [d for d in dimensions if d["dimension_handle"] not in refs] if refs else dimensions
        circles = _load_targets(conn, scope, params, inferred, circular=True, exclude=handle)
        lines = _load_targets(conn, scope, params, inferred, circular=False, exclude=handle)
        bindings = [_bind_one(d, circles, lines, tolerance) for d in inferred]
        _attach_primitive_keys(conn, scope, params, bindings)
        if not refs:
            return bindings

        # Fetch only the declared handles, in the same snapshot as the dimension
        # origins. Composite spans have no single primitive key.
        picks = sorted({ref["handle"].upper() for pair in refs.values() if valid_feature_refs(pair) for ref in pair})
        entities = {}
        if picks:
            rows = conn.execute(
                f"""SELECT e.native_handle, e.type, e.geometry FROM cad_entities e WHERE {scope}
                    AND e.native_handle IN (SELECT value FROM json_each(?))""",
                (*params, json.dumps(picks)),
            )
            entities = {h: {**entity_geometry({"geometry": g}), "type": kind} for h, kind, g in rows}
        by_handle = {d["dimension_handle"]: d for d in bindings}
        results = [
            _bind_features(d, refs[d["dimension_handle"]], entities, tolerance)
            if d["dimension_handle"] in refs else by_handle[d["dimension_handle"]]
            for d in dimensions
        ]
        if reference_snapshot is not None and any(
            row["status"] != "bound" and row["dimension_handle"] in supplied for row in results
        ):
            raise DimensionReferenceError("Saved dimension references failed the native feature span check.")
        if snapshot_out is None:
            return results
        if state is None:
            state = database._read_scan_state(conn)
        if not state.get("complete") or state.get("stale"):
            return results
        verified = {}
        for row in results:
            key = row["dimension_handle"]
            if row["status"] != "bound" or key not in refs or key not in aligned:
                continue
            # A looser ad hoc query must never export picks that constraint
            # extraction would reject on this very same scan.
            if tolerance != DEFAULT_SPAN_TOLERANCE:
                checked = _bind_features(row, refs[key], entities, DEFAULT_SPAN_TOLERANCE)
                if checked["status"] != "bound":
                    continue
            verified[key] = refs[key]
        if verified:
            table = _reference_table(verified, None)
            if current is None or table != supplied:
                current = _reference_snapshot(conn, scope, params, table)
            snapshot_out.update(current)
        return results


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
    handle: str, database: Optional[CADDatabase] = None, tolerance: float = 1e-3, *,
    feature_refs: list[dict] | None = None,
) -> ToolResult:
    rows = bind_dimensions_data(get_db(database), tolerance, handle=handle, require_dimension=True,
                                feature_refs=feature_refs) if handle else []
    if not rows:
        return error_result(
            f"No scanned dimension found for handle {handle}.",
            data={"handle": handle},
            next_tools=["scan_all_entities", "bind_all_dimensions"],
        )
    result = rows[0]
    handles = [handle, *target_handles(result)]
    return ok_result(
        f"Dimension {handle} binding status: {result.get('status')}.",
        data={"binding": result},
        handles=sorted(set(handles)),
        warnings=result.get("warnings", []),
        next_tools=["extract_drawing_constraints", "validate_geometry", "explain_entity"],
    )


def bind_all_dimensions(
    database: Optional[CADDatabase] = None, tolerance: float = DEFAULT_SPAN_TOLERANCE, *,
    feature_refs_by_handle: dict | None = None, reference_snapshot: dict | None = None,
) -> ToolResult:
    db = get_db(database)
    snapshot = {}
    try:
        bindings = bind_dimensions_data(
            db, tolerance, feature_refs_by_handle=feature_refs_by_handle,
            reference_snapshot=reference_snapshot, snapshot_out=snapshot,
        )
    except DimensionReferenceError as exc:
        return reference_error_result(exc)
    counts: Dict[str, int] = {}
    for binding in bindings:
        status = str(binding.get("status") or "unknown")
        counts[status] = counts.get(status, 0) + 1
    handles = sorted(
        {str(binding.get("dimension_handle")) for binding in bindings if binding.get("dimension_handle")}
        | {h for binding in bindings for h in target_handles(binding)}
    )
    warnings = ["Ambiguous dimensions remain unknown during constraint checks."]
    exported = snapshot.get("feature_refs_by_handle", {})
    omitted = [
        b["dimension_handle"] for b in bindings
        if b["status"] == "bound" and "feature_refs" in b and b["dimension_handle"] not in exported
    ]
    if omitted:
        warnings.append(
            f"Snapshot omitted {len(omitted)} spans. Export requires a complete current scan "
            f"and the constraint tolerance of {DEFAULT_SPAN_TOLERANCE:g}."
        )
    return ok_result(
        f"Bound {len(bindings)} dimension annotations.",
        data={"bindings": bindings, "status_counts": counts,
              **({"reference_snapshot": snapshot} if snapshot else {})},
        handles=handles,
        warnings=warnings,
        next_tools=["extract_drawing_constraints", "check_drawing_constraints", "validate_geometry"],
    )
