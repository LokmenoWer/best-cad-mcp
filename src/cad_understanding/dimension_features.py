"""Explicit feature picks for coplanar aligned dimensions, in drawing units."""

from __future__ import annotations

import math

from .plan_contract import finite_number, valid_feature_refs, valid_point


def _point(value):
    if not valid_point(value):
        raise ValueError("Missing or invalid feature coordinates.")
    return (*value, 0.0) if len(value) == 2 else tuple(value)


def _pick(entity: dict, snap: str, axis: tuple[float, float]) -> tuple:
    kind = entity.get("type")
    if kind == "AcDbLine" and snap in ("start", "end"):
        return _point(entity.get(snap, entity.get(f"{snap}_point")))
    if kind not in ("AcDbCircle", "AcDbArc") or snap not in ("min", "max", "center"):
        raise ValueError("Use start/end for lines or center/min/max for circles and arcs.")
    center = _point(entity.get("center"))
    radius = entity.get("radius")
    if not finite_number(radius) or radius <= 0:
        raise ValueError("Missing or invalid feature radius.")
    if snap == "center":
        return center
    if math.dist(_point(entity.get("normal")), (0, 0, 1)) > 1e-8:
        raise ValueError("Extremum requires a curve in the XY plane with positive Z normal.")
    dx, dy = axis if snap == "max" else (-axis[0], -axis[1])
    if kind == "AcDbArc":
        start, end = entity.get("start_angle"), entity.get("end_angle")
        unit = entity.get("angle_unit")
        if not all(map(finite_number, (start, end))) or unit not in ("degree", "radian"):
            raise ValueError("Arc sweep or angle units unavailable.")
        if unit == "degree":
            start, end = math.radians(start), math.radians(end)
        sweep = (end - start) % math.tau
        offset = (math.atan2(dy, dx) - start) % math.tau
        if not sweep or sweep + 1e-9 < offset < math.tau - 1e-9:
            raise ValueError("Requested extremum lies outside the arc sweep.")
    return center[0] + radius * dx, center[1] + radius * dy, center[2]


def projected_span(origins, refs, entities: dict, tolerance: float = 1e-3) -> dict:
    """A feature may be displaced along an extension line, never along the measured axis."""
    if not valid_feature_refs(refs) or not finite_number(tolerance) or tolerance < 0:
        raise ValueError("Expected two feature references and a nonnegative tolerance.")
    first, second = map(_point, origins)
    length = math.dist(first[:2], second[:2])
    if not math.isfinite(length) or length <= tolerance or abs(first[2] - second[2]) > tolerance:
        raise ValueError("Expected two distinct, coplanar dimension origins.")
    axis = ((second[0] - first[0]) / length, (second[1] - first[1]) / length)
    points, handles = [], []
    for ref, origin in zip(refs, (first, second)):
        handle = ref["handle"].upper()
        if handle not in entities:
            raise ValueError(f"Missing feature {handle}.")
        point = _pick(entities[handle], ref["snap"], axis)
        delta = (point[0] - origin[0]) * axis[0] + (point[1] - origin[1]) * axis[1]
        if not math.isfinite(delta) or abs(delta) > tolerance or abs(point[2] - origin[2]) > tolerance:
            raise ValueError(f"Feature {handle} does not meet its dimension extension line.")
        points.append(point)
        handles.append(handle)
    span = sum((points[1][i] - points[0][i]) * axis[i] for i in range(2))
    if not math.isfinite(span) or span <= 0 or abs(span - length) > tolerance:
        raise ValueError("Feature span differs from the dimension origins.")
    return {"handles": handles, "points": points, "axis": axis, "drawing_actual": span}
