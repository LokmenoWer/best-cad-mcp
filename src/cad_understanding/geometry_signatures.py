"""Canonical, finite WCS geometry shared by cached references and native readback."""

from __future__ import annotations

from fractions import Fraction
import math
import re

from .plan_contract import finite_number, valid_circle, valid_point

TOL = 1e-6
MAX_COORD = 1e9
POLYLINES = ("AcDbPolyline", "AcDb2dPolyline")


def point(value) -> list[float]:
    if not valid_point(value):
        raise ValueError("Expected finite WCS coordinates.")
    if max(map(abs, value)) > MAX_COORD:
        raise ValueError("Coordinates outside the supported range.")
    return [float(x) for x in value] + ([0.0] if len(value) == 2 else [])


def unit_axis(value) -> tuple[float, float]:
    if not valid_point(value) or len(value) != 2:
        raise ValueError("Expected a finite XY axis.")
    length = math.hypot(*value)
    if not TOL < length <= MAX_COORD:
        raise ValueError("Use a nonzero XY axis in range.")
    return value[0] / length, value[1] / length


def _angles(geometry):
    pairs = []
    for key in ("parameter", "angle"):
        a, b = geometry.get(f"start_{key}"), geometry.get(f"end_{key}")
        if a is None and b is None:
            continue
        unit = geometry.get(f"{key}_unit")
        if unit not in ("degree", "radian") or not all(finite_number(v) and abs(v) <= MAX_COORD for v in (a, b)):
            raise ValueError("Missing arc sweep or angle units. Rescan with standard detail.")
        if unit == "degree":
            a, b = math.radians(a), math.radians(b)
        if abs(b - a) >= math.tau or (b - a) % math.tau < 1e-9:
            raise ValueError("Invalid arc sweep.")
        pairs.append((a, b))
    if not pairs or math.dist(pairs[0], pairs[-1]) > 1e-8:
        raise ValueError("Missing or inconsistent arc angles. Rescan with standard detail.")
    return pairs[0]


def _segment(start, end, bulge=0):
    if abs(start[2] - end[2]) > TOL:
        raise ValueError("Only planar XY segments are supported.")
    length = math.dist(start, end)
    if length <= TOL:
        raise ValueError("Zero or unresolved segment length.")
    part = {"segment": "line", "start": start, "end": end, "length": length}
    if bulge:
        # Signed sagitta/chord ratio. Preserve the direction, including major arcs.
        dx, dy = end[0] - start[0], end[1] - start[1]
        k = (1 - bulge**2) / (4 * bulge)
        center = point([start[0] + dx/2 - dy*k, start[1] + dy/2 + dx*k, start[2]])
        sweep = 4 * math.atan(bulge)
        radius = math.dist(center, start)
        part.update(segment="arc", center=center, radius=radius, sweep=sweep, length=abs(sweep)*radius)
    return part


def _polyline(entity, geometry):
    properties = entity.get("properties") or {}
    if (not isinstance(properties, dict) or properties.get("scan_warning")
            or geometry.get("vertices_coordinate_system", "WCS") != "WCS"):
        raise ValueError("Unverified WCS vertices. Rescan with full topology.")
    vertices = geometry.get("vertices")
    closed = geometry.get("closed")
    if not isinstance(vertices, list) or not 2 <= len(vertices) <= 100000 or type(closed) is not bool:
        raise ValueError("Missing or unsupported polyline topology.")
    if "normal" in geometry and math.dist(point(geometry["normal"]), (0, 0, 1)) > 1e-8:
        raise ValueError("Polyline requires a positive Z normal.")
    points = [point(p) for p in vertices]
    if any(abs(p[2] - points[0][2]) > TOL for p in points):
        raise ValueError("Expected a planar XY polyline.")
    count = len(points) if closed else len(points)-1
    bulges = geometry.get("bulges", [0.0] * count)
    if (not isinstance(bulges, list) or len(bulges) not in (count, len(points))
            or any(not finite_number(b) or (b and not 1e-12 < abs(b) <= 1e12) for b in bulges)):
        raise ValueError("Missing or unsupported polyline bulges.")
    return {"closed": closed, "vertices": points, "bulges": [float(v) for v in bulges[:count]]}


def edge_signature(parent: dict, key: str) -> dict:
    if ((key == "e0" and parent["type"] == "AcDbLine")
            or (key == "c0" and parent["type"] in ("AcDbCircle", "AcDbArc"))):
        return {**parent, "primitive_key": key}
    if parent["type"] not in POLYLINES or not re.fullmatch(r"e(0|[1-9][0-9]{0,5})", key):
        raise ValueError("Expected a polyline edge with its parent handle.")
    i = int(key[1:])
    points, bulges = parent["vertices"], parent["bulges"]
    if i >= len(bulges):
        raise ValueError("Polyline edge is missing. Rescan with full topology.")
    points_count = len(points)
    edge = _segment(points[i], points[(i+1) % points_count], bulges[i])
    edge.update({k: parent[k] for k in ("handle", "type", "layer")})
    edge["primitive_key"] = key
    edge["neighbors"] = [points[i-1] if i or parent["closed"] else None,
                         points[(i+2) % points_count] if i+2 < points_count or parent["closed"] else None]
    return edge


def signature(entity: dict) -> dict:
    """Use native geometric facts only. Never infer missing coordinates from extents."""
    kind, layer = entity.get("type"), entity.get("layer")
    geometry = entity.get("geometry")
    if not isinstance(layer, str) or not layer.strip() or not isinstance(geometry, dict):
        raise ValueError("Missing geometry or layer. Rescan with standard detail.")
    result = {"handle": entity["handle"].upper(), "layer": layer, "type": kind}
    if kind == "AcDbLine":
        result.update(_segment(*(point(geometry.get(k, geometry.get(k + "_point"))) for k in ("start", "end"))))
    elif kind in ("AcDbCircle", "AcDbArc"):
        result.update(center=point(geometry.get("center")), radius=geometry.get("radius"), normal=geometry.get("normal"))
        if not valid_circle(result) or math.hypot(*result["normal"][:2]) > 1e-8:
            raise ValueError("A complete XY circle or arc with a native normal is required.")
        if not TOL < result["radius"] <= MAX_COORD:
            raise ValueError("Radius outside the supported range.")
        if kind == "AcDbArc":
            a, b = _angles(geometry)
            result.update(start_angle=a, end_angle=b, angle_unit="radian", length=(b-a) % math.tau * result["radius"])
    elif kind in POLYLINES:
        result.update(_polyline(entity, geometry))
    else:
        raise ValueError("Unsupported native geometry. Inspect the entity and use explicit coordinates.")
    return result


def matches(a, b, tolerance=TOL) -> bool:
    """Compare JSON facts with absolute drawing-unit and tighter angular tolerances."""
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(
            matches(a[k], b[k], 1e-8 if k in ("normal", "sweep", "bulges", "start_angle", "end_angle") else tolerance)
            for k in a
        )
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(matches(x, y, tolerance) for x, y in zip(a, b))
    if finite_number(a) and finite_number(b):
        return abs(a-b) <= tolerance
    return type(a) is type(b) and a == b


def intersection(first: dict, second: dict) -> list[float]:
    """Classify finite segments exactly for the supplied binary coordinates, round only the unique result."""
    if any(segment.get("segment") != "line" for segment in (first, second)):
        raise ValueError("Intersection requires two straight segments.")
    points = [p for line in (first, second) for p in (line["start"], line["end"])]
    if any(p[2] != 0 for p in points):
        raise ValueError("Intersection requires the world XY plane at Z=0.")

    def sub(a, b):
        return a[0]-b[0], a[1]-b[1]

    def cross(a, b):
        return a[0]*b[1] - a[1]*b[0]

    a, b, c, d = (tuple(map(Fraction, p[:2])) for p in points)
    r, s, delta = sub(b, a), sub(d, c), sub(c, a)
    det = cross(r, s)
    if not det:
        if cross(delta, r):
            raise ValueError("Parallel segments.")
        low, high = max(min(a, b), min(c, d)), min(max(a, b), max(c, d))
        if low < high:
            raise ValueError("Collinear overlap has no unique intersection.")
        if low > high:
            raise ValueError("Collinear segments are disjoint.")
        return [float(low[0]), float(low[1]), 0.0]
    t, u = cross(delta, s)/det, cross(delta, r)/det
    if not (0 <= t <= 1 and 0 <= u <= 1):
        raise ValueError("Intersection is outside the finite segments.")
    return [float(a[0] + t*r[0]), float(a[1] + t*r[1]), 0.0]
