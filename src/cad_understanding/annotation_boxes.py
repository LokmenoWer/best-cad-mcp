"""Check actual line segments against the open interior of declared annotation frames."""

from __future__ import annotations

import math

from .common import entity_geometry, entity_type
from .plan_contract import finite_number, valid_point


def valid_box(box) -> bool:
    if not isinstance(box, dict) or box.keys() - {"bbox", "handles"}:
        return False
    bounds = box.get("bbox")
    handles = box.get("handles", [])
    return (
        isinstance(bounds, list) and len(bounds) == 4 and all(map(finite_number, bounds))
        and bounds[0] < bounds[2] and bounds[1] < bounds[3]
        and isinstance(handles, list) and all(isinstance(h, str) and h.isalnum() for h in handles)
    )


def _dimension_segment(kind, geom):
    first = geom.get("extension_line_1_point")
    second = geom.get("extension_line_2_point")
    anchor = geom.get("dimension_line_point") or geom.get("planned_dimension_line_point")
    # A moved text position does not locate the dimension line.
    if not all(map(valid_point, (first, second, anchor))):
        return None
    if kind == "acdbrotateddimension":
        angle = geom.get("rotation")
        if not finite_number(angle):
            return None
        dx, dy = math.cos(angle), math.sin(angle)
    else:
        length = math.dist(first[:2], second[:2])
        if not length or not math.isfinite(length):
            return None
        dx, dy = (second[0] - first[0]) / length, (second[1] - first[1]) / length

    def project(point):
        along = (point[0] - anchor[0]) * dx + (point[1] - anchor[1]) * dy
        return anchor[0] + along * dx, anchor[1] + along * dy

    return project(first), project(second)


def _enters_box(first, second, bounds):
    # Clip the parameter interval on both axes. Edge contact and a single
    # corner touch have no interior interval, including for diagonal leaders.
    lo, hi = 0.0, 1.0
    if first[:2] == second[:2]:
        return False
    for i in (0, 1):
        start, delta = first[i], second[i] - first[i]
        low, high = bounds[i] + 1e-9, bounds[i + 2] - 1e-9
        if not delta:
            if not low < start < high:
                return False
            continue
        t1, t2 = (low - start) / delta, (high - start) / delta
        lo, hi = max(lo, min(t1, t2)), min(hi, max(t1, t2))
        if lo >= hi:
            return False
    return True


def annotation_crossings(entities, boxes, warnings):
    frames = [(box["bbox"], {h.upper() for h in box.get("handles", [])}) for box in boxes]
    skipped = 0
    for entity in entities:
        kind = entity_type(entity)
        if kind not in ("acdbline", "line", "acdbaligneddimension", "acdbrotateddimension"):
            continue
        geom = entity_geometry(entity)
        if kind.endswith("dimension"):
            segment = _dimension_segment(kind, geom)
        else:
            segment = geom.get("start", geom.get("start_point")), geom.get("end", geom.get("end_point"))
        if not segment or not all(map(valid_point, segment)):
            skipped += 1
            continue
        handle = entity["handle"].upper()
        for bounds, owners in frames:
            if handle not in owners and _enters_box(*segment, bounds):
                yield handle, segment, bounds, sorted(owners)
    if skipped:
        warnings.append(f"Annotation check skipped {skipped} lines or dimensions without reliable endpoints or anchors.")
