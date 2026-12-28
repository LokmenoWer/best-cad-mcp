"""Read-only block expansion and WCS XY area geometry helpers.

The expansion engine reads AutoCAD COM objects but never explodes, creates, or
updates drawing entities.  Every virtual record points back to its root INSERT.
"""
from __future__ import annotations

import fnmatch
import math
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from src.cad_utils import com_get

Matrix = Tuple[Tuple[float, float, float, float], ...]
IDENTITY: Matrix = (
    (1.0, 0.0, 0.0, 0.0),
    (0.0, 1.0, 0.0, 0.0),
    (0.0, 0.0, 1.0, 0.0),
)


def _point(value: Any, default: Optional[Sequence[float]] = None) -> List[float]:
    try:
        result = [float(value[0]), float(value[1]), float(value[2]) if len(value) > 2 else 0.0]
        if all(math.isfinite(v) for v in result):
            return result
    except Exception:
        pass
    return list(default or (0.0, 0.0, 0.0))


def _normal_basis(normal: Any) -> Tuple[List[float], List[float], List[float]]:
    nz = _point(normal, (0.0, 0.0, 1.0))
    length = math.sqrt(sum(v * v for v in nz))
    if length <= 1e-15:
        nz = [0.0, 0.0, 1.0]
    else:
        nz = [v / length for v in nz]
    nx, ny, z = nz
    if abs(nx) < 1.0 / 64.0 and abs(ny) < 1.0 / 64.0:
        ax = [z, 0.0, -nx]
    else:
        ax = [-ny, nx, 0.0]
    length = math.sqrt(sum(v * v for v in ax))
    ax = [v / length for v in ax]
    ay = [ny * ax[2] - z * ax[1], z * ax[0] - nx * ax[2], nx * ax[1] - ny * ax[0]]
    return ax, ay, nz


def _matmul(left: Matrix, right: Matrix) -> Matrix:
    rows = []
    for row in range(3):
        values = []
        for col in range(3):
            values.append(sum(left[row][k] * right[k][col] for k in range(3)))
        values.append(sum(left[row][k] * right[k][3] for k in range(3)) + left[row][3])
        rows.append(tuple(values))
    return tuple(rows)


def _transform(point: Sequence[float], matrix: Matrix) -> List[float]:
    return [sum(matrix[row][col] * point[col] for col in range(3)) + matrix[row][3] for row in range(3)]


def _block_matrix(block: Any, reference: Any) -> Matrix:
    ax, ay, az = _normal_basis(com_get(reference, "Normal", (0.0, 0.0, 1.0)))
    scale = [
        float(com_get(reference, name, 1.0) or 1.0)
        for name in ("XScaleFactor", "YScaleFactor", "ZScaleFactor")
    ]
    rotation = float(com_get(reference, "Rotation", 0.0) or 0.0)
    cosine, sine = math.cos(rotation), math.sin(rotation)
    local = (
        (cosine * scale[0], -sine * scale[1], 0.0),
        (sine * scale[0], cosine * scale[1], 0.0),
        (0.0, 0.0, scale[2]),
    )
    basis = (ax, ay, az)
    linear = [[sum(basis[k][row] * local[k][col] for k in range(3)) for col in range(3)] for row in range(3)]
    insertion = _point(com_get(reference, "InsertionPoint", (0.0, 0.0, 0.0)))
    origin = _point(com_get(block, "Origin", (0.0, 0.0, 0.0)))
    translation = [insertion[row] - sum(linear[row][col] * origin[col] for col in range(3)) for row in range(3)]
    return tuple(tuple(linear[row] + [translation[row]]) for row in range(3))


def _segment_count(radius: float, sweep: float, tolerance: float) -> int:
    radius = abs(float(radius))
    if radius <= tolerance or radius <= 1e-12:
        return 1
    ratio = max(-1.0, min(1.0, 1.0 - tolerance / radius))
    angle_step = 2.0 * math.acos(ratio)
    if angle_step <= 1e-12:
        return 4096
    return max(1, min(4096, int(math.ceil(abs(sweep) / angle_step))))


def _ocs_points(points: Iterable[Sequence[float]], normal: Any, elevation: Any = 0.0) -> List[List[float]]:
    ax, ay, az = _normal_basis(normal)
    z = float(elevation or 0.0)
    return [
        [p[0] * ax[i] + p[1] * ay[i] + ((p[2] if len(p) > 2 else 0.0) + z) * az[i] for i in range(3)]
        for p in points
    ]


def _sample_arc(center: Sequence[float], radius: float, start: float, sweep: float,
                tolerance: float, normal: Any) -> List[List[float]]:
    count = _segment_count(radius, sweep, tolerance)
    ax, ay, _ = _normal_basis(normal)
    return [
        [center[i] + radius * (ax[i] * math.cos(start + sweep * step / count)
                              + ay[i] * math.sin(start + sweep * step / count)) for i in range(3)]
        for step in range(count + 1)
    ]


def _curve_paths(ent: Any, object_name: str, tolerance: float) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Return WCS curves in the entity's current block-definition coordinates."""
    try:
        if object_name == "AcDbLine":
            return [{"points": [_point(ent.StartPoint), _point(ent.EndPoint)], "closed": False}], None
        if object_name == "AcDbCircle":
            center, normal = _point(ent.Center), com_get(ent, "Normal", (0.0, 0.0, 1.0))
            points = _sample_arc(center, abs(float(ent.Radius)), 0.0, 2.0 * math.pi, tolerance, normal)
            return [{"points": points[:-1], "closed": True}], None
        if object_name == "AcDbArc":
            center, normal = _point(ent.Center), com_get(ent, "Normal", (0.0, 0.0, 1.0))
            start = float(ent.StartAngle)
            sweep = (float(ent.EndAngle) - start) % (2.0 * math.pi)
            return [{"points": _sample_arc(center, abs(float(ent.Radius)), start, sweep, tolerance, normal),
                     "closed": False}], None
        if object_name == "AcDbEllipse":
            center = _point(ent.Center)
            major = _point(ent.MajorAxis)
            normal = _point(com_get(ent, "Normal", (0.0, 0.0, 1.0)), (0.0, 0.0, 1.0))
            ratio = abs(float(ent.RadiusRatio))
            start = float(com_get(ent, "StartParameter", 0.0) or 0.0)
            end = float(com_get(ent, "EndParameter", 2.0 * math.pi) or 0.0)
            sweep = end - start
            closed = abs(sweep - 2.0 * math.pi) <= 1e-7
            if not closed:
                sweep %= 2.0 * math.pi
            length = math.sqrt(sum(v * v for v in major))
            if length <= 1e-15 or ratio <= 1e-15:
                return [], "degenerate ellipse"
            nx, ny, nz = _normal_basis(normal)[2]
            minor = [(ny * major[2] - nz * major[1]) * ratio,
                     (nz * major[0] - nx * major[2]) * ratio,
                     (nx * major[1] - ny * major[0]) * ratio]
            count = _segment_count(length, sweep, tolerance)
            points = [[center[i] + major[i] * math.cos(start + sweep * step / count)
                       + minor[i] * math.sin(start + sweep * step / count) for i in range(3)]
                      for step in range(count + 1)]
            if closed:
                points = points[:-1]
            return [{"points": points, "closed": closed}], None
        if object_name in ("AcDbPolyline", "AcDb2dPolyline", "AcDb3dPolyline"):
            step = 2 if object_name == "AcDbPolyline" else 3
            raw = list(com_get(ent, "Coordinates", []) or [])
            vertices = [_point(raw[i:i + step]) for i in range(0, len(raw) - step + 1, step)]
            closed = bool(com_get(ent, "Closed", False))
            if len(vertices) < 2:
                return [], "polyline has fewer than two vertices"
            if object_name == "AcDb3dPolyline":
                points = vertices
            else:
                bulges = []
                for index in range(len(vertices) if closed else len(vertices) - 1):
                    try:
                        bulges.append(float(ent.GetBulge(index)))
                    except Exception:
                        bulges.append(0.0)
                sampled = [vertices[0]]
                pairs = list(zip(vertices, vertices[1:]))
                if closed:
                    pairs.append((vertices[-1], vertices[0]))
                for index, (start, end) in enumerate(pairs):
                    bulge = bulges[index] if index < len(bulges) else 0.0
                    dx, dy = end[0] - start[0], end[1] - start[1]
                    chord = math.hypot(dx, dy)
                    if abs(bulge) <= 1e-12 or chord <= 1e-12:
                        sampled.append(end)
                        continue
                    sweep = 4.0 * math.atan(bulge)
                    offset = chord * (1.0 - bulge * bulge) / (4.0 * bulge)
                    center = [start[0] + dx / 2.0 - dy / chord * offset,
                              start[1] + dy / 2.0 + dx / chord * offset]
                    radius = math.hypot(start[0] - center[0], start[1] - center[1])
                    angle = math.atan2(start[1] - center[1], start[0] - center[0])
                    count = _segment_count(radius, sweep, tolerance)
                    sampled.extend([center[0] + radius * math.cos(angle + sweep * n / count),
                                    center[1] + radius * math.sin(angle + sweep * n / count), 0.0]
                                   for n in range(1, count + 1))
                points = _ocs_points(sampled, com_get(ent, "Normal", (0.0, 0.0, 1.0)),
                                     com_get(ent, "Elevation", 0.0))
            if closed and len(points) > 1 and _distance(points[0], points[-1]) <= 1e-9:
                points = points[:-1]
            return [{"points": points, "closed": closed}], None
    except Exception as exc:
        return [], f"geometry read failed: {exc}"
    return [], None


def _distance(left: Sequence[float], right: Sequence[float]) -> float:
    return math.sqrt(sum((left[i] - right[i]) ** 2 for i in range(3)))


def _hatch_paths(ent: Any, tolerance: float) -> Tuple[List[Dict[str, Any]], List[str]]:
    paths, warnings = [], []
    for loop_index in range(int(com_get(ent, "NumberOfLoops", 0) or 0)):
        try:
            loop_entities = list(ent.GetLoopAt(loop_index))
        except Exception as exc:
            warnings.append(f"hatch loop {loop_index}: {exc}")
            continue
        curves = []
        for loop_ent in loop_entities:
            name = com_get(loop_ent, "ObjectName", "")
            entity_curves, warning = _curve_paths(loop_ent, name, tolerance)
            if warning:
                warnings.append(f"hatch loop {loop_index}: {warning}")
            curves.extend(entity_curves)
        closed_curves = [curve for curve in curves if curve["closed"]]
        open_curves = [curve for curve in curves if not curve["closed"] and len(curve["points"]) >= 2]
        paths.extend(closed_curves)
        while open_curves:
            combined = open_curves.pop(0)["points"]
            while _distance(combined[0], combined[-1]) > max(1e-7, tolerance * 10.0):
                for index, candidate in enumerate(open_curves):
                    points = candidate["points"]
                    if _distance(combined[-1], points[0]) <= max(1e-7, tolerance * 10.0):
                        combined.extend(points[1:])
                    elif _distance(combined[-1], points[-1]) <= max(1e-7, tolerance * 10.0):
                        combined.extend(list(reversed(points))[1:])
                    else:
                        continue
                    open_curves.pop(index)
                    break
                else:
                    warnings.append(f"hatch loop {loop_index}: open boundary skipped")
                    combined = []
                    break
            if combined:
                paths.append({"points": combined[:-1], "closed": True})
    return paths, warnings


def _signed_area(points: Sequence[Sequence[float]]) -> float:
    return 0.5 * sum(points[i][0] * points[(i + 1) % len(points)][1]
                     - points[(i + 1) % len(points)][0] * points[i][1]
                     for i in range(len(points)))


def _point_location(point: Sequence[float], polygon: Sequence[Sequence[float]]) -> int:
    """Return 1 inside, 0 on the boundary and -1 outside the polygon."""
    x, y = point[:2]
    inside = False
    for i, start in enumerate(polygon):
        end = polygon[(i + 1) % len(polygon)]
        dx, dy = end[0] - start[0], end[1] - start[1]
        cross = (x - start[0]) * dy - (y - start[1]) * dx
        if abs(cross) <= 1e-10 and min(start[0], end[0]) - 1e-10 <= x <= max(start[0], end[0]) + 1e-10 \
                and min(start[1], end[1]) - 1e-10 <= y <= max(start[1], end[1]) + 1e-10:
            return 0
        if (start[1] > y) != (end[1] > y):
            intersection = start[0] + (y - start[1]) * dx / dy
            if x < intersection:
                inside = not inside
    return 1 if inside else -1


def _point_in_polygon(point: Sequence[float], polygon: Sequence[Sequence[float]]) -> bool:
    return _point_location(point, polygon) >= 0


def _loop_probe(points: Sequence[Sequence[float]]) -> Sequence[float]:
    """Pick one interior point for all containment tests of a simple loop."""
    probe = points[0]
    best_span = 0.0
    for fixed, along in ((1, 0), (0, 1)):
        # Scan midway across the largest gap so nearly coincident vertex
        # levels after a block rotation cannot pin the scan to a shared edge.
        levels = sorted({point[fixed] for point in points})
        if len(levels) < 2:
            continue
        low, high = max(zip(levels, levels[1:]), key=lambda pair: pair[1] - pair[0])
        level = low + (high - low) / 2.0
        crossings = []
        for i, start in enumerate(points):
            end = points[(i + 1) % len(points)]
            if (start[fixed] > level) != (end[fixed] > level):
                t = (level - start[fixed]) / (end[fixed] - start[fixed])
                crossings.append(start[along] + t * (end[along] - start[along]))

        # Paired crossings bound interior intervals. Prefer room in both
        # directions to avoid thin parts near approximated curved boundaries.
        crossings.sort()
        for left, right in zip(crossings[::2], crossings[1::2]):
            span = min(high - low, right - left)
            if span > best_span:
                best_span = span
                midpoint = left + (right - left) / 2.0
                probe = (midpoint, level) if fixed == 1 else (level, midpoint)
    return probe


def _loop_depths(loops: Sequence[Dict[str, Any]]) -> List[int]:
    areas = [abs(_signed_area(loop["points"])) for loop in loops]
    depths = []
    for index, loop in enumerate(loops):
        probe = None
        depth = 0
        for other_index, other in enumerate(loops):
            if index == other_index or len(other["points"]) < 3:
                continue
            if areas[other_index] < areas[index] or (areas[other_index] == areas[index] and other_index > index):
                continue
            if probe is None:
                probe = _loop_probe(loop["points"])
            if _point_in_polygon(probe, other["points"]):
                depth += 1
        depths.append(depth)
    return depths


def _paths_area(paths: Sequence[Dict[str, Any]]) -> float:
    loops = [path for path in paths if path.get("closed") and len(path.get("points", [])) >= 3
             and abs(_signed_area(path["points"])) > 1e-12]
    depths = _loop_depths(loops)
    return max(0.0, sum((1.0 if depth % 2 == 0 else -1.0) * abs(_signed_area(loop["points"]))
                        for loop, depth in zip(loops, depths)))


class _LimitReached(Exception):
    pass


class BlockExpansionEngine:
    """Read model space and optionally walk INSERT definitions without mutation."""

    def __init__(self, document: Any):
        self.doc = document
        self.warnings: List[str] = []
        self.errors: List[Dict[str, str]] = []

    def _warning(self, message: str) -> None:
        if len(self.warnings) < 100:
            self.warnings.append(message)

    def expand(self, expand_blocks: bool = False, layers: Optional[List[str]] = None,
               exclude_blocks: Optional[List[str]] = None, handles: Optional[List[str]] = None,
               max_depth: int = 8, max_entities: int = 5000, chord_tolerance: float = 0.1) -> Dict[str, Any]:
        if not math.isfinite(chord_tolerance) or chord_tolerance <= 0:
            raise ValueError("chord_tolerance must be a finite positive number")
        max_depth = max(0, min(int(max_depth), 32))
        max_entities = max(0, min(int(max_entities), 100000))
        layer_filter = {name.casefold() for name in (layers or [])}
        handle_filter = {str(handle).upper() for handle in (handles or [])}
        excluded = [name.casefold() for name in (exclude_blocks or [])]
        entities: List[Dict[str, Any]] = []
        stats = {"top_level_entities": 0, "top_level_block_references": 0,
                 "block_references": 0, "expanded_blocks": 0, "anonymous_blocks": 0,
                 "virtual_entities": 0, "skipped_blocks": 0}
        truncated = False
        try:
            model_space = self.doc.ModelSpace
            for index in range(int(com_get(model_space, "Count", 0) or 0)):
                handle = ""
                try:
                    ent = model_space.Item(index)
                    handle = str(com_get(ent, "Handle", ""))
                    if handle_filter and handle.upper() not in handle_filter:
                        continue
                    stats["top_level_entities"] += 1
                    if com_get(ent, "ObjectName", "") == "AcDbBlockReference":
                        stats["top_level_block_references"] += 1
                    self._visit(ent, IDENTITY, "", [], None, None, None, 0, (), expand_blocks,
                                layer_filter, handle_filter, excluded, max_depth, max_entities,
                                chord_tolerance, entities, stats)
                except _LimitReached:
                    raise
                except Exception as exc:
                    if len(self.errors) < 100:
                        self.errors.append({"handle": handle, "error": str(exc)})
        except _LimitReached:
            truncated = True
        except Exception as exc:
            return {"success": False, "message": f"Effective entity query failed: {exc}",
                    "entities": [], "errors": self.errors, "warnings": self.warnings}
        for record in entities:
            record["area"] = _paths_area(record["paths"]) if record["paths"] else 0.0
        return {"success": True, "entities": entities, "expanded": expand_blocks,
                "truncated": truncated, "stats": stats, "warnings": self.warnings, "errors": self.errors,
                "coordinate_system": "WCS", "area_coordinate_system": "WCS XY projection"}

    def _visit(self, ent: Any, matrix: Matrix, root_handle: str, block_path: List[str],
               inherited_layer: Optional[str], inherited_color: Any, inherited_linetype: Optional[str],
               depth: int, lineage: Tuple[str, ...], expand_blocks: bool,
               layer_filter: set, handle_filter: set, excluded: List[str], max_depth: int,
               max_entities: int, tolerance: float, output: List[Dict[str, Any]], stats: Dict[str, int]) -> None:
        name = com_get(ent, "ObjectName", "Unknown")
        handle = str(com_get(ent, "Handle", ""))
        raw_layer = str(com_get(ent, "Layer", "0"))
        virtual = bool(root_handle)
        layer = inherited_layer if virtual and raw_layer == "0" else raw_layer
        layer = layer or "0"
        color = com_get(ent, "Color", 256)
        if virtual and color == 0:
            color = inherited_color if inherited_color is not None else 0
        linetype = com_get(ent, "Linetype", "ByLayer")
        if virtual and str(linetype).upper() == "BYBLOCK":
            linetype = inherited_linetype or "ByLayer"
        if name == "AcDbBlockReference" and expand_blocks:
            stats["block_references"] += 1
            block_name = str(com_get(ent, "Name", ""))
            effective_name = str(com_get(ent, "EffectiveName", block_name) or block_name)
            anonymous = block_name.startswith("*")
            if anonymous:
                stats["anonymous_blocks"] += 1
            if any(fnmatch.fnmatchcase(block_name.casefold(), pattern) or
                   fnmatch.fnmatchcase(effective_name.casefold(), pattern) for pattern in excluded):
                stats["skipped_blocks"] += 1
                return
            if block_name.upper().startswith("*D") or effective_name.upper().startswith("*D"):
                stats["skipped_blocks"] += 1
                return
            if depth >= max_depth:
                stats["skipped_blocks"] += 1
                self._warning(f"Maximum block depth {max_depth} reached at {effective_name} ({handle}).")
                return
            if block_name.casefold() in {item.casefold() for item in lineage}:
                stats["skipped_blocks"] += 1
                self._warning(f"Cyclic block reference skipped: {' -> '.join(lineage + (block_name,))}")
                return
            try:
                block = self.doc.Blocks.Item(block_name)
            except Exception:
                try:
                    block = self.doc.Blocks.Item(effective_name)
                except Exception as exc:
                    stats["skipped_blocks"] += 1
                    self._warning(f"Block {effective_name!r} could not be read: {exc}")
                    return
            if bool(com_get(block, "IsLayout", False)) or bool(com_get(block, "IsXRef", False)):
                stats["skipped_blocks"] += 1
                return
            stats["expanded_blocks"] += 1
            next_matrix = _matmul(matrix, _block_matrix(block, ent))
            next_root = root_handle or handle
            next_path = block_path + [effective_name]
            for index in range(int(com_get(block, "Count", 0) or 0)):
                try:
                    self._visit(block.Item(index), next_matrix, next_root, next_path, layer, color, linetype,
                                depth + 1, lineage + (block_name,), True, layer_filter, handle_filter,
                                excluded, max_depth, max_entities, tolerance, output, stats)
                except _LimitReached:
                    raise
                except Exception as exc:
                    if len(self.errors) < 100:
                        self.errors.append({"handle": next_root, "error": str(exc)})
            return
        if layer_filter and layer.casefold() not in layer_filter:
            return
        if len(output) >= max_entities:
            raise _LimitReached()
        paths, warning = _curve_paths(ent, name, tolerance)
        if name == "AcDbHatch":
            paths, hatch_warnings = _hatch_paths(ent, tolerance)
            for item in hatch_warnings:
                self._warning(f"{handle}: {item}")
        if warning:
            self._warning(f"{handle}: {warning}")
        transformed_paths = [{"points": [_transform(point, matrix) for point in path["points"]],
                              "closed": path["closed"]} for path in paths]
        record = {"handle": root_handle or handle, "source_handle": handle, "type": name,
                  "name": name.replace("AcDb", ""), "layer": layer, "color": color,
                  "linetype": linetype, "is_virtual": virtual, "paths": transformed_paths}
        if virtual:
            stats["virtual_entities"] += 1
            record.update({"root_insert_handle": root_handle, "block_path": list(block_path),
                           "block_name": block_path[-1] if block_path else "",
                           "is_anonymous": any(part.startswith("*") for part in lineage)})
        output.append(record)


def summarize_area(entities: List[Dict[str, Any]], unit_to_meters: Optional[float] = None) -> Dict[str, Any]:
    """Return raw and optional Shapely union areas for WCS XY closed paths."""
    if unit_to_meters is not None and (not math.isfinite(unit_to_meters) or unit_to_meters <= 0):
        raise ValueError("unit_to_meters must be a finite positive number")
    area_entities = [entity for entity in entities if entity.get("area", 0.0) > 0]
    raw = sum(float(entity.get("area", 0.0)) for entity in area_entities)
    result: Dict[str, Any] = {"area_entity_count": len(area_entities), "raw_sum_area": raw,
                              "effective_union_area": None, "overlap_area": None,
                              "area_units": "square drawing units (WCS XY projection)",
                              "union_available": False, "warnings": []}
    try:
        from shapely.geometry import GeometryCollection, Polygon
        from shapely.ops import unary_union
    except ImportError:
        result["warnings"].append("Install best-cad-mcp[geometry] (Shapely >= 2.0) for effective_union_area.")
    else:
        geometries = []
        for entity in area_entities:
            loops = [path for path in entity["paths"] if path.get("closed") and len(path.get("points", [])) >= 3
                     and abs(_signed_area(path["points"])) > 1e-12]
            geometry = GeometryCollection()
            for loop, depth in sorted(zip(loops, _loop_depths(loops)), key=lambda item: item[1]):
                polygon = Polygon([(point[0], point[1]) for point in loop["points"]])
                if not polygon.is_valid:
                    polygon = polygon.buffer(0)
                if polygon.is_empty:
                    continue
                geometry = geometry.union(polygon) if depth % 2 == 0 else geometry.difference(polygon)
            if not geometry.is_empty:
                geometries.append(geometry)
        union = unary_union(geometries)
        effective = float(union.area)
        result.update({"effective_union_area": effective, "overlap_area": max(0.0, raw - effective),
                       "union_available": True})
    if unit_to_meters is not None:
        factor = unit_to_meters * unit_to_meters
        result["unit_to_meters"] = unit_to_meters
        result["raw_sum_area_m2"] = raw * factor
        result["effective_union_area_m2"] = (result["effective_union_area"] * factor
                                               if result["effective_union_area"] is not None else None)
    return result
