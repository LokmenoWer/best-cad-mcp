"""AutoCAD block array placement and WCS extents."""

from __future__ import annotations

import math
from typing import Any

from src.polyline_geometry import ocs_axes


def initial_spacing(value: float) -> int:
    """AddMInsertBlock takes a Long, unlike the Double-valued spacing properties."""
    if not math.isfinite(value):
        raise ValueError("MInsert spacing must be finite.")
    if -(2**31) <= value < 2**31 and value == int(value):
        return int(value)
    # Use a representable, non-zero spacing for sub-unit and large intervals.
    return -1 if value < 0 else 1


def properties(minsert_ref: Any) -> dict:
    rows, cols = int(minsert_ref.Rows), int(minsert_ref.Columns)
    row_spacing, col_spacing = float(minsert_ref.RowSpacing), float(minsert_ref.ColumnSpacing)
    if min(rows, cols) < 1 or not all(map(math.isfinite, (row_spacing, col_spacing))):
        raise ValueError("Invalid AutoCAD MInsert placement.")
    return {"rows": rows, "cols": cols, "row_spacing": row_spacing, "col_spacing": col_spacing}


def verify(minsert_ref: Any, rows: int, cols: int, row_spacing: float, col_spacing: float) -> None:
    """Check every dimension, including values silently coerced by dispatch."""
    actual = properties(minsert_ref)
    if (
        actual["rows"] != rows
        or actual["cols"] != cols
        or not math.isclose(actual["row_spacing"], row_spacing, rel_tol=1e-12, abs_tol=1e-12)
        or not math.isclose(actual["col_spacing"], col_spacing, rel_tol=1e-12, abs_tol=1e-12)
    ):
        raise RuntimeError(f"Expected layout {(rows, cols, row_spacing, col_spacing)}, got {actual}")


def _validate_box(low, high) -> None:
    if len(low) != 3 or len(high) != 3 or any(a > b or not math.isfinite(b - a) for a, b in zip(low, high)):
        raise ValueError("Invalid or unrepresentable MInsert bounds.")


def array_bounds(minsert_ref: Any, lower, upper) -> tuple[list[float], list[float]]:
    """Expand the first instance's WCS bounds in constant time.

    In AutoCAD 2020 ActiveX, MInsert.GetBoundingBox covers only the first
    instance, including after Regen and reopen. Row/column intervals already
    include ScaleEntity. The two array vectors rotate in the extrusion plane.
    """
    _validate_box(lower, upper)
    grid = properties(minsert_ref)
    dx = (grid["cols"] - 1) * grid["col_spacing"]
    dy = (grid["rows"] - 1) * grid["row_spacing"]
    angle = float(minsert_ref.Rotation)
    normal = tuple(minsert_ref.Normal)
    length = math.hypot(*normal)
    if length <= 1e-15 or not all(map(math.isfinite, (dx, dy, length, angle))):
        raise ValueError("Invalid AutoCAD MInsert orientation or span.")
    x_axis, y_axis = ocs_axes([c / length for c in normal])
    c, s = math.cos(angle), math.sin(angle)
    low, high = list(lower), list(upper)
    for i, (x, y) in enumerate(zip(x_axis, y_axis)):
        column = dx * (c * x + s * y)
        row = dy * (c * y - s * x)
        low[i] += min(0, column) + min(0, row)
        high[i] += max(0, column) + max(0, row)
    _validate_box(low, high)
    return low, high
