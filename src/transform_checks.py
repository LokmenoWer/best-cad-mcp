"""WCS witnesses for ActiveX Move, Rotate and ScaleEntity on common entities."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from src import polyline_geometry

Point = tuple[float, float, float]
PointMap = Callable[[Point], Point]


def point(value: Iterable[float]) -> Point:
    coords = tuple(map(float, value))
    if len(coords) not in (2, 3) or not all(map(math.isfinite, coords)):
        raise ValueError("Expected two or three finite coordinates.")
    return coords[0], coords[1], coords[2] if len(coords) == 3 else 0.0


def translation(start: Point, end: Point) -> PointMap:
    delta = tuple(b - a for a, b in zip(start, end))
    return lambda p: point(v + d for v, d in zip(p, delta))


def scaling(center: Point, factor: float) -> PointMap:
    if not math.isfinite(factor) or factor <= 0:
        raise ValueError("Scale must be finite and positive.")
    return lambda p: point(c + (v - c) * factor for v, c in zip(p, center))


def _cross(a: Point, b: Point) -> Point:
    x, y, z = a
    u, v, w = b
    return y * w - z * v, z * u - x * w, x * v - y * u


def rotation(center: Point, angle: float, x_axis: Point, y_axis: Point) -> PointMap:
    # ActiveX Rotate uses a WCS base point and the current UCS Z direction.
    normal = _cross(x_axis, y_axis)
    length = math.hypot(*normal)
    if not math.isfinite(length) or length < 1e-12 or not math.isfinite(angle):
        raise ValueError("Invalid UCS axes or rotation angle.")
    axis = point(a / length for a in normal)
    cosine, sine = math.cos(angle), math.sin(angle)

    def rotate(p: Point) -> Point:
        delta = point(v - c for v, c in zip(p, center))
        axial = sum(v * a for v, a in zip(delta, axis)) * (1 - cosine)
        return point(
            c + v * cosine + w * sine + a * axial
            for c, v, w, a in zip(center, delta, _cross(axis, delta), axis)
        )

    return rotate


@dataclass(frozen=True)
class Geometry:
    points: tuple[Point, ...]
    radius: float | None = None
    scale_factors: Point | None = None

    def transformed(self, transform: PointMap, factor: float = 1.0) -> Geometry:
        radius = self.radius * factor if self.radius is not None else None
        scales = point(s * factor for s in self.scale_factors) if self.scale_factors is not None else None
        return Geometry(tuple(transform(p) for p in self.points), radius, scales)

    def verify(self, actual: Geometry) -> None:
        if len(actual.points) != len(self.points):
            raise RuntimeError("The number of control points changed.")
        for expected, observed in zip(self.points, actual.points):
            if any(not _close(e, a) for e, a in zip(expected, observed)):
                raise RuntimeError(f"Expected WCS point {expected}, observed {observed}.")
        if self.radius is not None and (actual.radius is None or not _close(self.radius, actual.radius)):
            raise RuntimeError(f"Expected radius {self.radius}, observed {actual.radius}.")
        if self.scale_factors is not None and (
            actual.scale_factors is None
            or any(not _close(e, a) for e, a in zip(self.scale_factors, actual.scale_factors))
        ):
            raise RuntimeError(f"Expected scale factors {self.scale_factors}, observed {actual.scale_factors}.")


def _close(expected: float, actual: float) -> bool:
    # Keep tolerances small even in large survey coordinates.
    tolerance = max(1e-8, 32 * math.ulp(expected), 32 * math.ulp(actual))
    return math.isfinite(expected) and math.isfinite(actual) and abs(expected - actual) <= tolerance


def capture(entity: Any, operation: str) -> Geometry:
    kind = entity.ObjectName
    if kind == "AcDbLine":
        return Geometry((point(entity.StartPoint), point(entity.EndPoint)))
    if kind == "AcDbArc":
        return Geometry((point(entity.Center), point(entity.StartPoint), point(entity.EndPoint)), float(entity.Radius))
    if kind == "AcDbCircle":
        return Geometry((point(entity.Center),), float(entity.Radius))
    if kind == "AcDbEllipse":
        return Geometry((point(entity.Center), point(entity.StartPoint), point(entity.EndPoint)))
    if kind == "AcDbPoint":
        return Geometry((point(entity.Coordinates),))
    if kind == "AcDbPolyline" or (kind in {"AcDb2dPolyline", "AcDb3dPolyline"} and entity.Type == 0):
        vertices = polyline_geometry.vertices(entity)
        if kind == "AcDb3dPolyline":
            return Geometry(tuple(point(p) for p in vertices))
        normal = point(entity.Normal)
        x_axis, y_axis = polyline_geometry.ocs_axes(normal)
        z = float(entity.Elevation)
        return Geometry(tuple(
            point(x * a + y * b + z * n for a, b, n in zip(x_axis, y_axis, normal))
            for x, y in vertices
        ))
    # The insertion point alone never moves when it is also the pivot.
    if kind in {"AcDbBlockReference", "AcDbMInsertBlock"} and operation == "scale":
        scales = point((entity.XScaleFactor, entity.YScaleFactor, entity.ZScaleFactor))
        return Geometry((point(entity.InsertionPoint),), scale_factors=scales)
    if kind in {"AcDbBlockReference", "AcDbMInsertBlock", "AcDbMText"}:
        anchor = point(entity.InsertionPoint)
        if operation == "rotate":
            x_axis, y_axis = polyline_geometry.ocs_axes(point(entity.Normal))
            angle = float(entity.Rotation)
            cosine, sine = math.cos(angle), math.sin(angle)
            tip = point(p + x * cosine + y * sine for p, x, y in zip(anchor, x_axis, y_axis))
            return Geometry((anchor, tip))
        return Geometry((anchor,))
    # A translation preserves the world bounding box. Rotation changes its
    # extrema, and annotation size can be independent of a scale operation.
    if operation == "move":
        try:
            low, high = entity.GetBoundingBox()
        except Exception:
            # Unbounded or custom objects do not always expose extents.
            return Geometry(())
        return Geometry((point(low), point(high)))
    return Geometry(())
