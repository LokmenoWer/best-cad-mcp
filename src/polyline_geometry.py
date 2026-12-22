"""AcadLWPolyline, AcadPolyline and Acad3DPolyline use different coordinate layouts."""

from __future__ import annotations

import math
from typing import Any


def ocs_axes(normal: list[float] | tuple[float, ...]) -> tuple[list[float], list[float]]:
    """Construct the in-plane axes from a unit normal using AutoCAD's arbitrary-axis rule."""
    nx, ny, nz = normal
    if abs(nx) < 1.0 / 64.0 and abs(ny) < 1.0 / 64.0:
        axis_x = [nz, 0.0, -nx]  # WCS Y axis cross normal.
    else:
        axis_x = [-ny, nx, 0.0]  # WCS Z axis cross normal.
    length = math.sqrt(sum(c * c for c in axis_x))
    if not math.isfinite(length) or length <= 1e-15:
        raise ValueError("Invalid OCS normal.")
    axis_x = [c / length for c in axis_x]
    axis_y = [
        ny * axis_x[2] - nz * axis_x[1],
        nz * axis_x[0] - nx * axis_x[2],
        nx * axis_x[1] - ny * axis_x[0],
    ]
    return axis_x, axis_y


def vertices(polyline: Any) -> list[tuple[float, ...]]:
    """Return OCS pairs for planar entities and WCS triples for a 3D polyline."""
    kind = polyline.ObjectName
    if kind not in ("AcDbPolyline", "AcDb2dPolyline", "AcDb3dPolyline"):
        raise ValueError("Expected a polyline.")
    if kind != "AcDbPolyline" and polyline.Type != 0:
        raise ValueError("Fit and spline polylines do not have simple segment parameters.")
    stride = 2 if kind == "AcDbPolyline" else 3
    dimensions = 3 if kind == "AcDb3dPolyline" else 2
    coordinates = tuple(polyline.Coordinates)
    if not coordinates or len(coordinates) % stride or not all(math.isfinite(c) for c in coordinates):
        raise ValueError("Invalid polyline coordinates.")
    return [coordinates[i : i + dimensions] for i in range(0, len(coordinates), stride)]


def segment_bulge(polyline: Any, index: int, count: int) -> float:
    if not 0 <= index < count - 1 + int(bool(polyline.Closed)):
        raise ValueError("Segment index outside the polyline.")
    value = 0.0 if polyline.ObjectName == "AcDb3dPolyline" else float(polyline.GetBulge(index))
    if not math.isfinite(value):
        raise ValueError("Invalid polyline bulge.")
    return value


def point_at_parameter(polyline: Any, param: float) -> tuple[float, ...]:
    """Interpolate a fractional vertex index in the entity's own coordinate system."""
    points = vertices(polyline)
    count = len(points)
    if not math.isfinite(param) or not 0 <= param <= count - 1 + int(bool(polyline.Closed)):
        raise ValueError("Parameter outside the polyline.")
    index = math.floor(param)
    fraction = param - index
    start = points[index % count]
    if not fraction:
        return start
    end = points[(index + 1) % count]
    bulge = segment_bulge(polyline, index, count)
    if not bulge:
        return tuple(a + fraction * (b - a) for a, b in zip(start, end))

    # Rotate about the arc centre in the chord basis. The half-angle form avoids
    # subtracting nearly equal coordinates when the radius is large.
    angle = 4.0 * math.atan(bulge) * fraction
    half_sine = math.sin(angle / 2.0)
    offset = 0.25 * (1.0 / bulge - bulge)
    along = half_sine * half_sine + offset * math.sin(angle)
    across = 2 * offset * half_sine * half_sine - 0.5 * math.sin(angle)
    dx = end[0] - start[0]
    dy = end[1] - start[1]
    return start[0] + along * dx - across * dy, start[1] + along * dy + across * dx
