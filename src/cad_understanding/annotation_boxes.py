"""Check segments and circular curves against the open interior of declared XY frames."""

from __future__ import annotations

import math
from collections import Counter
from itertools import pairwise

from .common import entity_geometry, entity_type
from .plan_contract import finite_number, valid_point

_SUPPORTED = ("line", "circle", "arc", "aligneddimension", "rotateddimension")
_EPSILON = 1e-9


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
    if kind == "rotateddimension":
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
        low, high = bounds[i] + _EPSILON, bounds[i + 2] - _EPSILON
        if low >= high:
            return False
        if not delta:
            if not low < start < high:
                return False
            continue
        t1, t2 = (low - start) / delta, (high - start) / delta
        lo, hi = max(lo, min(t1, t2)), min(hi, max(t1, t2))
        if lo >= hi:
            return False
    return True


def _circular_curve(kind, geom):
    center, radius = geom.get("center"), geom.get("radius")
    if not valid_point(center) or not finite_number(radius) or radius <= 0:
        return None
    normal = geom.get("normal", (0, 0, 1))
    # A tilted circle projects to an ellipse. A reversed arc also needs an
    # object-coordinate transform before its angular limits can be used.
    if not valid_point(normal) or len(normal) != 3 or math.hypot(*normal[:2]) > 1e-9:
        return None
    if not math.isclose(abs(normal[2]) if kind == "circle" else normal[2], 1):
        return None
    curve = {"type": kind, "center": center, "radius": radius}
    if kind == "circle":
        return curve

    # Native scan parameters preserve more precision than the legacy angles.
    key = "parameter" if geom.get("start_parameter") is not None else "angle"
    start, end = geom.get(f"start_{key}"), geom.get(f"end_{key}")
    if not all(map(finite_number, (start, end))):
        return None
    unit = str(geom.get(f"{key}_unit", "radian")).lower()
    if unit in {"degree", "degrees", "deg"}:
        start, end = math.radians(start), math.radians(end)
    elif unit not in {"radian", "radians", "rad"}:
        return None
    delta = end - start
    if not math.isfinite(delta) or delta == 0:
        return None
    return {**curve, "start_angle": start % math.tau, "sweep": delta % math.tau or math.tau, "angle_unit": "radian"}


def _curve_enters_box(curve, bounds):
    cx, cy = curve["center"][:2]
    radius = curve["radius"]
    xmin, ymin = bounds[0] - cx + _EPSILON, bounds[1] - cy + _EPSILON
    xmax, ymax = bounds[2] - cx - _EPSILON, bounds[3] - cy - _EPSILON
    if xmin >= xmax or ymin >= ymax:
        return False
    # The open rectangle must contain points both nearer and farther than
    # the radius. This also rules out a circle enclosing the entire frame.
    nearest = math.hypot(max(xmin, -xmax, 0), max(ymin, -ymax, 0))
    farthest = math.hypot(max(abs(xmin), abs(xmax)), max(abs(ymin), abs(ymax)))
    if not nearest < radius < farthest:
        return False
    if curve["type"] == "circle":
        return True

    # Each root of x(t) or y(t) on a frame edge splits the sweep into
    # intervals of constant inside/outside state. Test one point per interval.
    start, sweep = curve["start_angle"], curve["sweep"]
    cuts = {0.0, sweep}
    for offset, edges in ((0.0, (xmin, xmax)), (math.pi / 2, (ymin, ymax))):
        for edge in edges:
            if abs(edge) <= radius:
                angle = math.acos(edge / radius)
                for root in (offset + angle, offset - angle):
                    t = (root - start) % math.tau
                    if 0 < t < sweep:
                        cuts.add(t)
    for lo, hi in pairwise(sorted(cuts)):
        mid = start + (lo + hi) / 2
        if xmin < radius * math.cos(mid) < xmax and ymin < radius * math.sin(mid) < ymax:
            return True
    return False


def annotation_crossings(entities, boxes, warnings, *, coverage=None):
    """Yield each non-owner crossing and summarize which objects could be tested."""
    frames = [(box["bbox"], {h.upper() for h in box.get("handles", [])}) for box in boxes]
    if coverage is not None:
        coverage.update(status="missing_input", box_count=len(frames), supported_types=list(_SUPPORTED))
    if not frames:
        return
    common_owners = set.intersection(*(owners for _, owners in frames))
    checked, skipped, unsupported = Counter(), Counter(), Counter()
    hits = 0
    for entity in entities:
        handle = str(entity.get("handle") or "").upper()
        if handle in common_owners:
            continue
        kind = entity_type(entity).removeprefix("acdb") or "unknown"
        if kind not in _SUPPORTED:
            unsupported[kind] += 1
            continue
        geom = entity_geometry(entity)
        circular = kind in ("arc", "circle")
        if circular:
            shape = _circular_curve(kind, geom)
        elif kind.endswith("dimension"):
            shape = _dimension_segment(kind, geom)
        else:
            shape = geom.get("start", geom.get("start_point")), geom.get("end", geom.get("end_point"))
        if not handle or not shape or (not circular and not all(map(valid_point, shape))):
            skipped[kind] += 1
            continue
        checked[kind] += 1
        for bounds, owners in frames:
            if handle in owners:
                continue
            enters = _curve_enters_box(shape, bounds) if circular else _enters_box(*shape, bounds)
            if enters:
                hits += 1
                yield handle, shape, bounds, sorted(owners)
    if skipped:
        warnings.append(f"Annotation check skipped {skipped.total()} entities without reliable XY geometry or handles.")
    if unsupported:
        warnings.append(f"Annotation check does not cover {', '.join(sorted(unsupported))}.")
    if coverage is not None:
        status = "failed" if hits else "passed"
        if not hits and (skipped or unsupported):
            status = "partial" if checked else "unsupported"
        coverage.update(status=status, hit_count=hits, checked_by_type=dict(checked),
                        skipped_by_type=dict(skipped), unsupported_by_type=dict(unsupported))
