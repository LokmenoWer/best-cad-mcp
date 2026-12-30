"""Image-to-CAD trace preparation, spec validation, and CADPlan compilation."""

from __future__ import annotations

from io import BytesIO
import json
import math
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from src import cad_export, image_artifacts
from src.cad_database import CADDatabase
from src.image_artifacts import ImageAccessError, ImageFile

from . import image_evidence
from .common import (
    current_scope,
    decode_json,
    ensure_understanding_schema,
    get_db,
    json_text,
    now_iso,
    stable_id,
)
from .result import ToolResult, error_result, ok_result

SUPPORTED_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp"}
SUPPORTED_KINDS = {
    "line",
    "circle",
    "arc",
    "ellipse",
    "ellipse_arc",
    "polyline",
    "paired_ellipse_arcs",
    "rectangle",
    "chamfered_rectangle",
    "filleted_rectangle",
    "hole",
    "slot",
    "centerline",
    "dimension",
    "text",
    "leader",
    "hatch",
    "table",
    "pattern",
    "bulkhead",
}
FEATURE_KINDS = {
    "chamfered_rectangle",
    "filleted_rectangle",
    "hole",
    "slot",
    "pattern",
    "hatch",
    "paired_ellipse_arcs",
    "bulkhead",
}
GEOMETRY_KINDS = {
    "line",
    "circle",
    "arc",
    "ellipse",
    "ellipse_arc",
    "polyline",
    "paired_ellipse_arcs",
    "rectangle",
    "chamfered_rectangle",
    "filleted_rectangle",
    "hole",
    "slot",
    "centerline",
    "hatch",
    "pattern",
}
ANNOTATION_KINDS = {"dimension", "text", "leader"}
TABLE_KINDS = {"table"}
DEFAULT_TARGET_WIDTH = 1000.0
DEFAULT_TRACE_MAX_DIMENSION = 4096
TRACE_TILE_DEDUPLICATION_TOLERANCE_PX = 0.5
DEFAULT_LAYERS = {
    "object": "M-OBJECT",
    "hole": "M-HOLE",
    "centerline": "M-CENTER",
    "dimension": "M-DIM",
    "text": "M-TEXT",
    "hatch": "M-HATCH",
    "table": "M-TABLE",
    "reference": "REF-IMAGE",
}
BBox = List[float]

_TRACE_DEDUPLICATION_SECTIONS = {"features", "geometry"}
_TRACE_DEDUPLICATION_KINDS = {
    "line",
    "circle",
    "arc",
    "ellipse",
    "ellipse_arc",
    "polyline",
    "paired_ellipse_arcs",
    "rectangle",
    "chamfered_rectangle",
    "filleted_rectangle",
    "hole",
    "slot",
    "centerline",
    "bulkhead",
}
_TRACE_REFERENCE_KEYS = {
    "ids",
    "member_ids",
    "members",
    "instances",
    "boundary_ids",
    "boundaries",
    "source",
    "target",
    "from",
    "to",
    "from_id",
    "to_id",
    "pattern_id",
    "hatch_id",
    "member_id",
    "boundary_id",
    "geometry_id",
    "feature_id",
    "annotation_id",
    "table_id",
    "source_member_id",
    "seed_member_id",
    "prototype_id",
    "base_member_id",
    "prototype_member_id",
}


def _safe_step_id(value: Any, fallback: str) -> str:
    raw = str(value or fallback)
    safe = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in raw.lower()).strip("_")
    return safe or fallback


_TRACE_DESCRIPTIONS = {
    "normalized": "Normalized source image for global visual context.",
    "high_contrast": "Autocontrasted grayscale view for reading fine mechanical strokes and dimensions.",
    "edges": "Edge-emphasized view for separating contours, hatches, centerlines, and dimension lines.",
}


def _trace_artifacts(files: Dict[str, ImageFile]) -> List[Dict[str, str]]:
    artifacts = []
    for role, description in _TRACE_DESCRIPTIONS.items():
        if role in files:
            files[role].check()
            artifacts.append({"role": role, "image_path": str(files[role].path), "description": description})
    return artifacts


def _normalize(source: ImageFile) -> Tuple[Any, int, int]:
    content = source.read()
    suffix = source.path.suffix.lower()
    try:
        from PIL import Image, ImageOps
    except ImportError:
        if suffix == ".bmp" and content[:2] == b"BM":
            width = int.from_bytes(content[18:22], "little", signed=True)
            height = abs(int.from_bytes(content[22:26], "little", signed=True))
            if width > 0 and height > 0:
                return None, width, height
        raise ValueError("Install Pillow to normalize this image.")
    with Image.open(BytesIO(content), formats=[image_artifacts.pillow_format(suffix)]) as original:
        image = ImageOps.exif_transpose(original)
        image.thumbnail((DEFAULT_TRACE_MAX_DIMENSION, DEFAULT_TRACE_MAX_DIMENSION))
        return image.convert("RGB"), image.width, image.height


def _render_trace(batch: cad_export.ImageBatch, path: Path, source: ImageFile, image: Any) -> str:
    if image is None:
        with image_artifacts.output_path(path).open("xb") as stream:
            stream.write(source.read())
        return batch.add(path, "normalized")
    from PIL import ImageFilter, ImageOps

    with image_artifacts.output_path(path).open("xb") as stream:
        image.save(stream, format="PNG")
    normalized = batch.add(path, "normalized")
    contrast = ImageOps.autocontrast(ImageOps.grayscale(image))
    edges = ImageOps.autocontrast(contrast.filter(ImageFilter.FIND_EDGES))
    for role, raster in (("high_contrast", contrast), ("edges", edges)):
        output = path.with_name(f"{path.stem}_{role}.png")
        with image_artifacts.output_path(output).open("xb") as stream:
            raster.save(stream, format="PNG")
        batch.add(output, role)
    return normalized


def _build_tiles(batch: cad_export.ImageBatch,
                 normalized_path: Path,
                 source_image: Any,
                 image_width: int,
                 image_height: int,
                 tile_size: int = 768,
                 tile_overlap: float = 0.2) -> Dict[str, Any]:
    if image_width <= 0 or image_height <= 0:
        return {"tile_index_path": "", "tiles": [], "warnings": ["Image dimensions are unavailable."]}
    step = max(1, int(tile_size * (1.0 - max(0.0, min(tile_overlap, 0.8)))))
    tiles: List[Dict[str, Any]] = []
    warnings: List[str] = []
    tile_dir = normalized_path.with_name(f"{normalized_path.stem}_tiles")
    if source_image is not None:
        image_artifacts.output_directory(tile_dir).mkdir()
    else:
        warnings.append("Pillow unavailable. Tile index contains coordinate windows only.")
    try:
        tile_id = 1
        for y in range(0, image_height, step):
            y2 = min(image_height, y + tile_size)
            if y2 - y < max(64, tile_size // 4) and y > 0:
                continue
            for x in range(0, image_width, step):
                x2 = min(image_width, x + tile_size)
                if x2 - x < max(64, tile_size // 4) and x > 0:
                    continue
                tile_name = f"T{tile_id:03d}"
                global_bbox = [float(x), float(y), float(x2), float(y2)]
                local_width = int(x2 - x)
                local_height = int(y2 - y)
                tile_path = tile_dir / f"{tile_name}.png"
                published_tile = ""
                if source_image is not None:
                    with image_artifacts.output_path(tile_path).open("xb") as stream:
                        source_image.crop((x, y, x2, y2)).save(stream, format="PNG")
                    published_tile = batch.add(tile_path, f"tile:{tile_name}")
                tiles.append({
                    "tile_id": tile_name,
                    "image_path": published_tile,
                    "crop_ready": bool(published_tile),
                    "coordinate_space": "tile_local",
                    "global_pixel_bbox": global_bbox,
                    # Compatibility alias retained for existing tile-index consumers.
                    "pixel_bbox": global_bbox,
                    "local_pixel_bbox": [0.0, 0.0, float(local_width), float(local_height)],
                    "image": {"width": local_width, "height": local_height},
                    "local_to_global": [
                        [1.0, 0.0, float(x)],
                        [0.0, 1.0, float(y)],
                        [0.0, 0.0, 1.0],
                    ],
                })
                tile_id += 1
    finally:
        if source_image is not None:
            source_image.close()
    index_path = normalized_path.with_name(f"{normalized_path.stem}_tiles.json")
    payload = {
        "source_image_path": str(batch.files[normalized_path]),
        "image": {"width": image_width, "height": image_height},
        "tile_size": tile_size,
        "tile_overlap": tile_overlap,
        "tiles": tiles,
    }
    published_index = batch.write_text(index_path, json.dumps(payload, indent=2, ensure_ascii=False), "index")
    return {"tile_index_path": published_index, "tiles": tiles, "warnings": warnings}


def _load_tile_index(trace: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Load a prepared trace's immutable tile sidecar without touching the DWG."""
    if not trace:
        return {"tiles": []}
    try:
        files = image_evidence.lookup(trace, "trace", trace["image_id"])
        image_evidence.require(files, "source", trace.get("image_path"))
        image_evidence.require(files, "normalized", trace.get("normalized_image_path"))
        index = image_evidence.require(files, "index", trace.get("tile_index_path"))
        payload = json.loads(index.read())
    except (KeyError, TypeError, ValueError, OSError):
        return {"tiles": []}
    return payload if isinstance(payload, dict) else {"tiles": []}


def _trace_tiles_by_id(trace: Optional[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {
        str(tile.get("tile_id") or "").strip().upper(): tile
        for tile in _load_tile_index(trace).get("tiles", [])
        if isinstance(tile, dict) and str(tile.get("tile_id") or "").strip()
    }


_ABSOLUTE_POINT_KEYS = {
    "center", "start", "end", "start_point", "end_point", "point", "position",
    "insertion_point", "text_point", "leader_point", "origin", "measure_point",
    "chord_point", "dim_line_point", "array_center", "pattern_center", "polar_center",
    "p1", "p2",
}
_ABSOLUTE_POINT_LIST_KEYS = {
    "vertices", "points", "polyline", "samples", "sample_points", "measure_points",
    "pixel_points", "chamfer_points", "extension_points", "boundary_points",
    "control_points",
}
_PIXEL_BBOX_KEYS = {"pixel_bbox", "bbox"}
_PIXEL_VECTOR_KEYS = {"major_axis"}
_PIXEL_SCALAR_KEYS = {
    "radius", "major_radius", "minor_radius", "pixel_radius", "pixel_distance",
    "pixel_length", "diameter", "spacing", "offset",
}


def _translate_pixel_payload(value: Any,
                             offset_x: float,
                             offset_y: float,
                             parent_key: str = "") -> Any:
    """Translate absolute pixel coordinates while preserving vectors and measurements."""
    if parent_key in _PIXEL_BBOX_KEYS and isinstance(value, (list, tuple)) and len(value) >= 4:
        try:
            return [
                float(value[0]) + offset_x,
                float(value[1]) + offset_y,
                float(value[2]) + offset_x,
                float(value[3]) + offset_y,
                *list(value[4:]),
            ]
        except Exception:
            return value
    if parent_key in _ABSOLUTE_POINT_KEYS and isinstance(value, (list, tuple)) and len(value) >= 2:
        try:
            return [float(value[0]) + offset_x, float(value[1]) + offset_y, *list(value[2:])]
        except Exception:
            return value
    if parent_key in _ABSOLUTE_POINT_LIST_KEYS and isinstance(value, (list, tuple)):
        if value and all(isinstance(component, (int, float)) for component in value):
            flat = list(value)
            translated_flat: List[Any] = []
            for index in range(0, len(flat), 2):
                if index + 1 >= len(flat):
                    translated_flat.append(flat[index])
                    break
                translated_flat.extend([
                    float(flat[index]) + offset_x,
                    float(flat[index + 1]) + offset_y,
                ])
            return translated_flat
        translated = []
        for point in value:
            if isinstance(point, (list, tuple)) and len(point) >= 2:
                try:
                    translated.append([
                        float(point[0]) + offset_x,
                        float(point[1]) + offset_y,
                        *list(point[2:]),
                    ])
                    continue
                except Exception:
                    pass
            translated.append(_translate_pixel_payload(point, offset_x, offset_y))
        return translated
    if isinstance(value, dict):
        return {
            key: nested if key in {"source_ref", "evidence"} else _translate_pixel_payload(
                nested, offset_x, offset_y, key
            )
            for key, nested in value.items()
        }
    if isinstance(value, list):
        return [_translate_pixel_payload(item, offset_x, offset_y) for item in value]
    return value


def _pixel_points_for_bounds(value: Any, parent_key: str = "") -> List[List[float]]:
    points: List[List[float]] = []
    if parent_key in _PIXEL_BBOX_KEYS and isinstance(value, (list, tuple)) and len(value) >= 4:
        try:
            return [[float(value[0]), float(value[1])], [float(value[2]), float(value[3])]]
        except Exception:
            return []
    if parent_key in _ABSOLUTE_POINT_KEYS and isinstance(value, (list, tuple)) and len(value) >= 2:
        try:
            return [[float(value[0]), float(value[1])]]
        except Exception:
            return []
    if parent_key in _ABSOLUTE_POINT_LIST_KEYS and isinstance(value, (list, tuple)):
        if value and all(isinstance(component, (int, float)) for component in value):
            for index in range(0, len(value) - 1, 2):
                points.append([float(value[index]), float(value[index + 1])])
            return points
        for point in value:
            if isinstance(point, (list, tuple)) and len(point) >= 2:
                try:
                    points.append([float(point[0]), float(point[1])])
                except Exception:
                    pass
        return points
    if isinstance(value, dict):
        for key, nested in value.items():
            if key not in {"source_ref", "evidence"}:
                points.extend(_pixel_points_for_bounds(nested, key))
    elif isinstance(value, list):
        for item in value:
            points.extend(_pixel_points_for_bounds(item))
    return points


def _positive_image_dimensions(value: Any) -> Optional[Tuple[float, float]]:
    if not isinstance(value, dict):
        return None
    try:
        width = float(value.get("width"))
        height = float(value.get("height"))
    except (TypeError, ValueError, OverflowError):
        return None
    if not all(math.isfinite(component) and component > 0.0
               for component in (width, height)):
        return None
    if (
        not math.isclose(width, round(width), rel_tol=0.0, abs_tol=1e-9)
        or not math.isclose(height, round(height), rel_tol=0.0, abs_tol=1e-9)
    ):
        return None
    return float(round(width)), float(round(height))


def _finite_affine_matrix(value: Any) -> Optional[List[List[float]]]:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        return None
    matrix: List[List[float]] = []
    for row in value:
        if not isinstance(row, (list, tuple)) or len(row) != 3:
            return None
        try:
            numeric_row = [float(component) for component in row]
        except (TypeError, ValueError, OverflowError):
            return None
        if not all(math.isfinite(component) for component in numeric_row):
            return None
        matrix.append(numeric_row)
    if not all(
        math.isclose(matrix[2][index], expected, rel_tol=0.0, abs_tol=1e-12)
        for index, expected in enumerate((0.0, 0.0, 1.0))
    ):
        return None
    return matrix


def _matrix_multiply(left: List[List[float]],
                     right: List[List[float]]) -> List[List[float]]:
    return [
        [
            float(sum(
                left[row][index] * right[index][column] for index in range(3)
            ))
            for column in range(3)
        ]
        for row in range(3)
    ]


def _matrices_close(actual: Any, expected: List[List[float]]) -> bool:
    matrix = _finite_affine_matrix(actual)
    return bool(matrix) and all(
        math.isclose(
            matrix[row][column], expected[row][column],
            rel_tol=1e-10, abs_tol=1e-10,
        )
        for row in range(3)
        for column in range(3)
    )


def _trace_tile_coordinate_contract(tile: Dict[str, Any]) -> Optional[
        Tuple[float, float, List[List[float]]]
]:
    global_bbox = _normalize_bbox(
        tile.get("global_pixel_bbox") or tile.get("pixel_bbox")
    )
    dimensions = _positive_image_dimensions(tile.get("image"))
    if global_bbox is None or dimensions is None:
        return None
    width, height = dimensions
    if (
        not math.isclose(
            global_bbox[2] - global_bbox[0], width,
            rel_tol=0.0, abs_tol=1e-9,
        )
        or not math.isclose(
            global_bbox[3] - global_bbox[1], height,
            rel_tol=0.0, abs_tol=1e-9,
        )
    ):
        return None
    expected = [
        [1.0, 0.0, global_bbox[0]],
        [0.0, 1.0, global_bbox[1]],
        [0.0, 0.0, 1.0],
    ]
    if tile.get("local_to_global") is not None and not _matrices_close(
        tile.get("local_to_global"), expected
    ):
        return None
    return width, height, expected


def _has_pixel_scalar(value: Any, parent_key: str = "") -> bool:
    if parent_key in _PIXEL_SCALAR_KEYS and isinstance(value, (int, float)):
        return True
    if isinstance(value, dict):
        return any(
            _has_pixel_scalar(nested, key)
            for key, nested in value.items()
            if key not in {"source_ref", "evidence", "coordinate_normalization"}
        )
    if isinstance(value, list):
        return any(_has_pixel_scalar(item) for item in value)
    return False


def _transform_pixel_payload(value: Any,
                             scale_x: float,
                             scale_y: float,
                             offset_x: float,
                             offset_y: float,
                             parent_key: str = "") -> Any:
    """Apply a safe scale/translation to absolute pixel geometry."""
    if parent_key in _PIXEL_BBOX_KEYS and isinstance(value, (list, tuple)) and len(value) >= 4:
        try:
            return [
                float(value[0]) * scale_x + offset_x,
                float(value[1]) * scale_y + offset_y,
                float(value[2]) * scale_x + offset_x,
                float(value[3]) * scale_y + offset_y,
                *list(value[4:]),
            ]
        except (TypeError, ValueError, OverflowError):
            return value
    if parent_key in _ABSOLUTE_POINT_KEYS and isinstance(value, (list, tuple)) and len(value) >= 2:
        try:
            return [
                float(value[0]) * scale_x + offset_x,
                float(value[1]) * scale_y + offset_y,
                *list(value[2:]),
            ]
        except (TypeError, ValueError, OverflowError):
            return value
    if parent_key in _PIXEL_VECTOR_KEYS and isinstance(value, (list, tuple)) and len(value) >= 2:
        try:
            return [
                float(value[0]) * scale_x,
                float(value[1]) * scale_y,
                *list(value[2:]),
            ]
        except (TypeError, ValueError, OverflowError):
            return value
    if parent_key in _ABSOLUTE_POINT_LIST_KEYS and isinstance(value, (list, tuple)):
        if value and all(isinstance(component, (int, float)) for component in value):
            flat = list(value)
            transformed_flat: List[Any] = []
            for index in range(0, len(flat), 2):
                if index + 1 >= len(flat):
                    transformed_flat.append(flat[index])
                    break
                transformed_flat.extend([
                    float(flat[index]) * scale_x + offset_x,
                    float(flat[index + 1]) * scale_y + offset_y,
                ])
            return transformed_flat
        transformed = []
        for point in value:
            if isinstance(point, (list, tuple)) and len(point) >= 2:
                try:
                    transformed.append([
                        float(point[0]) * scale_x + offset_x,
                        float(point[1]) * scale_y + offset_y,
                        *list(point[2:]),
                    ])
                    continue
                except (TypeError, ValueError, OverflowError):
                    pass
            transformed.append(_transform_pixel_payload(
                point, scale_x, scale_y, offset_x, offset_y
            ))
        return transformed
    if parent_key in _PIXEL_SCALAR_KEYS and isinstance(value, (int, float)):
        # The caller rejects non-uniform scaling when scalar pixel lengths are
        # present, so either axis is the same exact conversion here.
        return float(value) * scale_x
    if isinstance(value, dict):
        return {
            key: nested if key in {"source_ref", "evidence", "coordinate_normalization"}
            else _transform_pixel_payload(
                nested, scale_x, scale_y, offset_x, offset_y, key
            )
            for key, nested in value.items()
        }
    if isinstance(value, list):
        return [
            _transform_pixel_payload(
                item, scale_x, scale_y, offset_x, offset_y
            )
            for item in value
        ]
    return value


def _normalize_observed_trace_item(item: Dict[str, Any],
                                   source_ref: Dict[str, Any],
                                   trace: Optional[Dict[str, Any]]) -> Tuple[
                                       Dict[str, Any], List[str]
                                   ]:
    if not trace:
        return item, ["observed-image source_ref requires a prepared image trace"]
    if str(source_ref.get("schema_version") or "") != "VisualSourceRef/v1":
        return item, [
            "observed-image source_ref must use schema_version VisualSourceRef/v1"
        ]
    image_id = str(source_ref.get("image_id") or "")
    if not image_id or image_id != str(trace.get("image_id") or ""):
        return item, ["source_ref.image_id does not match the prepared image trace"]
    observed_dimensions = _positive_image_dimensions(source_ref.get("observed_image"))
    declared_source_dimensions = _positive_image_dimensions(source_ref.get("source_image"))
    global_dimensions = _positive_image_dimensions({
        "width": trace.get("image_width"),
        "height": trace.get("image_height"),
    })
    if (
        observed_dimensions is None
        or declared_source_dimensions is None
        or global_dimensions is None
    ):
        return item, ["source_ref image dimensions must be finite positive integers"]
    tile_id = str(source_ref.get("tile_id") or "").strip().upper()
    if tile_id:
        tile = _trace_tiles_by_id(trace).get(tile_id)
        if tile is None:
            return item, [
                f"unknown source_ref.tile_id {tile_id}; it is not in the prepared trace"
            ]
        tile_contract = _trace_tile_coordinate_contract(tile)
        if tile_contract is None:
            return item, [f"trace tile {tile_id} has an invalid coordinate contract"]
        source_width, source_height, source_to_global = tile_contract
        expected_source_space = "tile_local"
    else:
        source_width, source_height = global_dimensions
        source_to_global = [
            [1.0, 0.0, 0.0],
            [0.0, 1.0, 0.0],
            [0.0, 0.0, 1.0],
        ]
        expected_source_space = "image_global"
    declared_width, declared_height = declared_source_dimensions
    if (
        not math.isclose(declared_width, source_width, rel_tol=0.0, abs_tol=1e-9)
        or not math.isclose(declared_height, source_height, rel_tol=0.0, abs_tol=1e-9)
    ):
        return item, ["source_ref source dimensions do not match the prepared artifact"]
    if str(source_ref.get("source_coordinate_space") or "") != expected_source_space:
        return item, [
            f"source_ref.source_coordinate_space must be {expected_source_space}"
        ]
    if str(source_ref.get("global_coordinate_space") or "") != "image_global":
        return item, ["source_ref.global_coordinate_space must be image_global"]
    observed_width, observed_height = observed_dimensions
    if observed_width > source_width or observed_height > source_height:
        return item, ["observed image dimensions cannot exceed mapped source dimensions"]
    width_ratio = observed_width / source_width
    height_ratio = observed_height / source_height
    rounding_tolerance = max(1.0 / source_width, 1.0 / source_height) + 1e-12
    if abs(width_ratio - height_ratio) > rounding_tolerance:
        return item, ["observed image dimensions are not a valid aspect-preserving resize"]
    observed_to_source = [
        [source_width / observed_width, 0.0, 0.0],
        [0.0, source_height / observed_height, 0.0],
        [0.0, 0.0, 1.0],
    ]
    observed_to_global = _matrix_multiply(source_to_global, observed_to_source)
    for key, expected in (
        ("observed_to_source", observed_to_source),
        ("source_to_global", source_to_global),
        ("observed_to_global", observed_to_global),
    ):
        if not _matrices_close(source_ref.get(key), expected):
            return item, [
                f"source_ref.{key} is missing or inconsistent with image dimensions"
            ]
    observed_points = _pixel_points_for_bounds({
        key: value for key, value in item.items()
        if key not in {"source_ref", "evidence", "coordinate_normalization"}
    })
    if any(
        not math.isfinite(point[0]) or not math.isfinite(point[1])
        or point[0] < 0.0 or point[1] < 0.0
        or point[0] > observed_width or point[1] > observed_height
        for point in observed_points
    ):
        return item, ["observed-image pixel geometry is outside the embedded image bounds"]
    scale_x = observed_to_source[0][0]
    scale_y = observed_to_source[1][1]
    if (
        not math.isclose(scale_x, scale_y, rel_tol=1e-10, abs_tol=1e-10)
        and _has_pixel_scalar(item)
    ):
        return item, [
            "non-uniform observed-image scaling cannot safely normalize scalar pixel measurements"
        ]
    translated = _transform_pixel_payload(
        item,
        scale_x,
        scale_y,
        source_to_global[0][2],
        source_to_global[1][2],
    )
    global_width, global_height = global_dimensions
    global_points = _pixel_points_for_bounds({
        key: value for key, value in translated.items()
        if key not in {"source_ref", "evidence", "coordinate_normalization"}
    })
    if any(
        not math.isfinite(point[0]) or not math.isfinite(point[1])
        or point[0] < 0.0 or point[1] < 0.0
        or point[0] > global_width or point[1] > global_height
        for point in global_points
    ):
        return item, ["normalized pixel geometry is outside the trace image bounds"]
    normalized_ref = dict(source_ref)
    normalized_ref["observed_coordinate_space"] = "observed_image"
    normalized_ref["coordinate_space"] = "image_global"
    translated["source_ref"] = normalized_ref
    translated["coordinate_normalization"] = {
        "normalized_coordinate_space": "image_global",
        "observed_coordinate_space": "observed_image",
        "tile_id": tile_id,
        "observed_to_source": observed_to_source,
        "source_to_global": source_to_global,
        "observed_to_global": observed_to_global,
    }
    return translated, []


def _normalize_item_coordinate_frame(raw: Dict[str, Any],
                                     trace: Optional[Dict[str, Any]]) -> Tuple[Dict[str, Any], List[str]]:
    """Rebase tile-local VLM evidence into normalized-image/global pixels."""
    item = dict(raw)
    normalization = item.get("coordinate_normalization")
    if isinstance(normalization, dict) and normalization.get("normalized_coordinate_space") == "image_global":
        return item, []
    source_ref = item.get("source_ref")
    if source_ref in (None, ""):
        return item, []
    if not isinstance(source_ref, dict):
        return item, ["source_ref must be an object"]
    source_ref = dict(source_ref)
    coordinate_space = str(source_ref.get("coordinate_space") or "").strip().lower()
    tile_id = str(source_ref.get("tile_id") or "").strip().upper()
    if coordinate_space in {"observed_image", "model_image", "rendered_image"}:
        return _normalize_observed_trace_item(item, source_ref, trace)
    if tile_id and not coordinate_space:
        return item, ["source_ref.coordinate_space is required when tile_id is provided"]
    if coordinate_space in {"", "image_global", "global", "normalized_global", "source_global"}:
        source_ref["coordinate_space"] = "image_global"
        item["source_ref"] = source_ref
        return item, []
    if coordinate_space not in {"tile_local", "local"}:
        return item, ["source_ref.coordinate_space must be image_global or tile_local"]
    if not tile_id:
        return item, ["source_ref.tile_id is required for tile_local coordinates"]
    tile = _trace_tiles_by_id(trace).get(tile_id)
    if tile is None:
        return item, [f"unknown source_ref.tile_id {tile_id}; it is not in the prepared trace"]
    global_bbox = tile.get("global_pixel_bbox") or tile.get("pixel_bbox") or []
    local_image = tile.get("image") or {}
    if not isinstance(global_bbox, list) or len(global_bbox) < 4:
        return item, [f"tile {tile_id} has no valid global_pixel_bbox"]
    offset_x, offset_y = float(global_bbox[0]), float(global_bbox[1])
    local_width = float(local_image.get("width") or (float(global_bbox[2]) - offset_x))
    local_height = float(local_image.get("height") or (float(global_bbox[3]) - offset_y))
    local_points = _pixel_points_for_bounds({
        key: value for key, value in item.items() if key not in {"source_ref", "evidence"}
    })
    if any(
        point[0] < 0.0 or point[1] < 0.0
        or point[0] > local_width or point[1] > local_height
        for point in local_points
    ):
        return item, [f"tile-local pixel geometry is outside {tile_id} bounds"]
    local_bbox = _normalize_bbox(item.get("pixel_bbox") or item.get("bbox"))
    translated = _translate_pixel_payload(item, offset_x, offset_y)
    translated_ref = dict(source_ref)
    translated_ref.update({"artifact_role": "tile", "tile_id": tile_id, "coordinate_space": "tile_local"})
    translated["coordinate_normalization"] = {
        "normalized_coordinate_space": "image_global",
        "observed_coordinate_space": "tile_local",
        "tile_id": tile_id,
        "local_to_global": tile.get("local_to_global") or [
            [1.0, 0.0, offset_x], [0.0, 1.0, offset_y], [0.0, 0.0, 1.0],
        ],
    }
    if local_bbox:
        translated["coordinate_normalization"]["local_pixel_bbox"] = local_bbox
        translated["coordinate_normalization"]["global_pixel_bbox"] = [
            local_bbox[0] + offset_x,
            local_bbox[1] + offset_y,
            local_bbox[2] + offset_x,
            local_bbox[3] + offset_y,
        ]
    translated["source_ref"] = translated_ref
    return translated, []


def _normalize_bbox(value: Any) -> Optional[BBox]:
    if not isinstance(value, (list, tuple)) or len(value) < 4:
        return None
    try:
        x1, y1, x2, y2 = [float(v) for v in value[:4]]
    except Exception:
        return None
    if x2 < x1:
        x1, x2 = x2, x1
    if y2 < y1:
        y1, y2 = y2, y1
    if x2 - x1 <= 0.0 or y2 - y1 <= 0.0:
        return None
    return [x1, y1, x2, y2]


def _bbox_in_image(bbox: BBox, width: int, height: int) -> bool:
    x1, y1, x2, y2 = bbox
    return x2 >= 0.0 and y2 >= 0.0 and x1 <= float(width) and y1 <= float(height)


def _point(value: Any) -> Optional[List[float]]:
    if not isinstance(value, (list, tuple)) or len(value) < 2:
        return None
    try:
        return [float(value[0]), float(value[1])]
    except Exception:
        return None


def _points(value: Any) -> List[List[float]]:
    if not isinstance(value, (list, tuple)):
        return []
    if value and all(isinstance(v, (int, float)) for v in value):
        return [p for p in (_point(value[i:i + 2]) for i in range(0, len(value), 2)) if p]
    return [p for p in (_point(item) for item in value) if p]


def _number(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except Exception:
        return None
    if not math.isfinite(number):
        return None
    return number


def _trace_values_close(left: Any,
                        right: Any,
                        tolerance: float = TRACE_TILE_DEDUPLICATION_TOLERANCE_PX) -> bool:
    """Compare normalized geometry payloads without relaxing structure."""
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return (
            math.isfinite(float(left))
            and math.isfinite(float(right))
            and math.isclose(
                float(left), float(right), rel_tol=0.0, abs_tol=tolerance
            )
        )
    if isinstance(left, dict) and isinstance(right, dict):
        return set(left) == set(right) and all(
            _trace_values_close(left[key], right[key], tolerance)
            for key in left
        )
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(
            _trace_values_close(a, b, tolerance) for a, b in zip(left, right)
        )
    return left == right


def _trace_points_close(left: Sequence[Sequence[float]],
                        right: Sequence[Sequence[float]],
                        tolerance: float = TRACE_TILE_DEDUPLICATION_TOLERANCE_PX) -> bool:
    return len(left) == len(right) and all(
        len(a) >= 2
        and len(b) >= 2
        and math.dist((float(a[0]), float(a[1])), (float(b[0]), float(b[1])))
        <= tolerance
        for a, b in zip(left, right)
    )


def _trace_paths_equivalent(left: Sequence[Sequence[float]],
                            right: Sequence[Sequence[float]],
                            closed: bool) -> bool:
    """Match paths independent of traversal direction and closed-path start vertex."""
    if len(left) != len(right) or not left:
        return False
    candidates: List[List[Sequence[float]]] = [list(right), list(reversed(right))]
    if closed:
        candidates = [
            candidate[offset:] + candidate[:offset]
            for candidate in candidates
            for offset in range(len(candidate))
        ]
    return any(_trace_points_close(left, candidate) for candidate in candidates)


def _trace_geometry_payload(value: Any) -> Any:
    """Remove observation-only metadata from nested primitive descriptions."""
    if isinstance(value, dict):
        ignored = {
            "confidence",
            "evidence",
            "fit_error_px",
            "source_ref",
            "coordinate_normalization",
            "source_observations",
        }
        return {
            key: _trace_geometry_payload(nested)
            for key, nested in value.items()
            if key not in ignored
        }
    if isinstance(value, list):
        return [_trace_geometry_payload(item) for item in value]
    return value


def _trace_geometry_descriptor(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Return a conservative, kind-aware descriptor in image-global pixels."""
    kind = str(item.get("kind") or item.get("type") or "").strip().lower()
    if kind not in _TRACE_DEDUPLICATION_KINDS:
        return None
    raw_geometry = item.get("pixel_geometry")
    geometry = raw_geometry if isinstance(raw_geometry, dict) else {}

    if kind in {"line", "centerline"}:
        points = _points(
            geometry.get("points")
            or geometry.get("vertices")
            or item.get("points")
        )
        if len(points) >= 2:
            return {"mode": "path", "closed": False, "points": [points[0], points[-1]]}
        start = _point(
            geometry.get("p1")
            or geometry.get("start")
            or geometry.get("start_point")
            or item.get("p1")
        )
        end = _point(
            geometry.get("p2")
            or geometry.get("end")
            or geometry.get("end_point")
            or item.get("p2")
        )
        if start and end:
            return {"mode": "path", "closed": False, "points": [start, end]}

    if kind in {"circle", "hole"}:
        center = _point(geometry.get("center") or item.get("center"))
        radius = _number(
            geometry.get("radius")
            if geometry.get("radius") is not None
            else item.get("radius")
        )
        if center and radius is not None:
            return {"mode": "radial", "center": center, "radius": radius}

    points = _points(
        geometry.get("vertices")
        or geometry.get("points")
        or geometry.get("samples")
        or item.get("vertices")
        or item.get("points")
    )
    if points:
        closed = bool(
            geometry.get("closed")
            or item.get("closed")
            or kind in {
                "circle",
                "hole",
                "rectangle",
                "chamfered_rectangle",
                "filleted_rectangle",
                "slot",
            }
        )
        if closed and len(points) > 1 and _trace_points_close(points[:1], points[-1:]):
            points = points[:-1]
        return {"mode": "path", "closed": closed, "points": points}

    parameter_keys = (
        "center",
        "radius",
        "major_radius",
        "minor_radius",
        "major_axis",
        "major_vector",
        "radius_ratio",
        "minor_ratio",
        "axis_ratio",
        "start_angle",
        "end_angle",
        "start_parameter",
        "end_parameter",
        "start",
        "end",
        "p1",
        "p2",
        "closed",
        "bulges",
        "segments",
        "curves",
    )
    parameters = {
        key: _trace_geometry_payload(geometry[key])
        for key in parameter_keys
        if key in geometry
    }
    if parameters:
        return {"mode": "parameters", "parameters": parameters}

    bbox = _normalize_bbox(item.get("pixel_bbox") or item.get("bbox"))
    if bbox:
        return {"mode": "bbox", "bbox": bbox}
    return None


def _trace_geometry_equivalent(left: Dict[str, Any], right: Dict[str, Any]) -> bool:
    if str(left.get("kind") or "").lower() != str(right.get("kind") or "").lower():
        return False
    left_descriptor = _trace_geometry_descriptor(left)
    right_descriptor = _trace_geometry_descriptor(right)
    if not left_descriptor or not right_descriptor:
        return False
    if left_descriptor.get("mode") != right_descriptor.get("mode"):
        return False
    if left_descriptor["mode"] == "path":
        if bool(left_descriptor.get("closed")) != bool(right_descriptor.get("closed")):
            return False
        return _trace_paths_equivalent(
            left_descriptor["points"],
            right_descriptor["points"],
            bool(left_descriptor.get("closed")),
        )
    if left_descriptor["mode"] == "radial":
        return (
            _trace_points_close(
                [left_descriptor["center"]], [right_descriptor["center"]]
            )
            and math.isclose(
                float(left_descriptor["radius"]),
                float(right_descriptor["radius"]),
                rel_tol=0.0,
                abs_tol=TRACE_TILE_DEDUPLICATION_TOLERANCE_PX,
            )
        )
    return _trace_values_close(left_descriptor, right_descriptor)


def _trace_semantics_compatible(left: Dict[str, Any], right: Dict[str, Any]) -> bool:
    """Refuse to merge coincident primitives with conflicting semantic fields."""
    observation_keys = {
        "id",
        "confidence",
        "evidence",
        "source_ref",
        "coordinate_normalization",
        "pixel_bbox",
        "bbox",
        "pixel_geometry",
        "source_observations",
        "observation_ids",
        "deduplicated_observation_count",
    }
    shared = (set(left) & set(right)) - observation_keys
    return all(
        _trace_values_close(left[key], right[key], tolerance=1e-9)
        for key in shared
    )


def _trace_item_tile_ids(item: Dict[str, Any]) -> List[str]:
    values: List[Dict[str, Any]] = [item]
    observations = item.get("source_observations")
    if isinstance(observations, list):
        values.extend(value for value in observations if isinstance(value, dict))
    tile_ids: List[str] = []
    for value in values:
        source_ref = value.get("source_ref")
        normalization = value.get("coordinate_normalization")
        tile_id = str(
            (source_ref.get("tile_id") if isinstance(source_ref, dict) else "")
            or (
                normalization.get("tile_id")
                if isinstance(normalization, dict)
                else ""
            )
            or ""
        ).strip().upper()
        if tile_id and tile_id not in tile_ids:
            tile_ids.append(tile_id)
    return tile_ids


def _trace_tiles_overlap(left: Dict[str, Any], right: Dict[str, Any]) -> bool:
    left_bbox = _normalize_bbox(
        left.get("global_pixel_bbox") or left.get("pixel_bbox")
    )
    right_bbox = _normalize_bbox(
        right.get("global_pixel_bbox") or right.get("pixel_bbox")
    )
    if left_bbox is None or right_bbox is None:
        return False
    return (
        min(left_bbox[2], right_bbox[2]) > max(left_bbox[0], right_bbox[0])
        and min(left_bbox[3], right_bbox[3]) > max(left_bbox[1], right_bbox[1])
    )


def _trace_items_have_overlapping_tile_provenance(
    left: Dict[str, Any],
    right: Dict[str, Any],
    tiles_by_id: Dict[str, Dict[str, Any]],
) -> bool:
    left_tile_ids = _trace_item_tile_ids(left)
    right_tile_ids = _trace_item_tile_ids(right)
    return any(
        left_tile_id != right_tile_id
        and left_tile_id in tiles_by_id
        and right_tile_id in tiles_by_id
        and _trace_tiles_overlap(
            tiles_by_id[left_tile_id], tiles_by_id[right_tile_id]
        )
        for left_tile_id in left_tile_ids
        for right_tile_id in right_tile_ids
    )


def _trace_source_observation(item: Dict[str, Any]) -> Dict[str, Any]:
    observation = {"id": str(item.get("id") or "")}
    for key in (
        "confidence",
        "source_ref",
        "coordinate_normalization",
        "pixel_bbox",
        "pixel_geometry",
        "evidence",
    ):
        if key in item:
            observation[key] = item[key]
    return observation


def _trace_observations(item: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw = item.get("source_observations")
    if isinstance(raw, list) and raw:
        return [value for value in raw if isinstance(value, dict)]
    return [_trace_source_observation(item)]


def _merge_trace_tile_observation(canonical: Dict[str, Any],
                                  duplicate: Dict[str, Any]) -> None:
    observations = [*_trace_observations(canonical), *_trace_observations(duplicate)]
    unique: List[Dict[str, Any]] = []
    signatures = set()
    for observation in observations:
        signature = json.dumps(observation, sort_keys=True, default=str)
        if signature not in signatures:
            signatures.add(signature)
            unique.append(observation)
    canonical["source_observations"] = unique
    observation_ids = list(dict.fromkeys(
        str(observation.get("id") or "")
        for observation in unique
        if str(observation.get("id") or "")
    ))
    canonical["observation_ids"] = observation_ids
    canonical["deduplicated_observation_count"] = max(0, len(unique) - 1)
    observation_keys = {
        "id",
        "confidence",
        "evidence",
        "source_ref",
        "coordinate_normalization",
        "pixel_bbox",
        "bbox",
        "pixel_geometry",
        "source_observations",
        "observation_ids",
        "deduplicated_observation_count",
    }
    for key, value in duplicate.items():
        if key not in observation_keys and key not in canonical:
            canonical[key] = value


def _find_equivalent_trace_item(
    section: str,
    candidate: Dict[str, Any],
    existing: Sequence[Dict[str, Any]],
    tiles_by_id: Dict[str, Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    if section not in _TRACE_DEDUPLICATION_SECTIONS:
        return None
    for item in existing:
        if (
            _trace_items_have_overlapping_tile_provenance(
                item, candidate, tiles_by_id
            )
            and _trace_geometry_equivalent(item, candidate)
            and _trace_semantics_compatible(item, candidate)
        ):
            return item
    return None


def _canonical_trace_id(value: str, aliases: Dict[str, str]) -> str:
    current = value
    visited = set()
    while current in aliases and current not in visited:
        visited.add(current)
        current = aliases[current]
    return current


def _remap_trace_references(value: Any,
                            aliases: Dict[str, str],
                            parent_key: str = "") -> Any:
    """Remap removed observation IDs without rewriting evidence/provenance."""
    if not aliases:
        return value
    if parent_key in _TRACE_REFERENCE_KEYS and isinstance(value, str):
        return _canonical_trace_id(value, aliases)
    if isinstance(value, dict):
        return {
            key: nested
            if key in {
                "evidence",
                "source_ref",
                "coordinate_normalization",
                "source_observations",
                "deduplication",
            }
            else _remap_trace_references(nested, aliases, key)
            for key, nested in value.items()
        }
    if isinstance(value, list):
        remapped = [
            _remap_trace_references(item, aliases, parent_key) for item in value
        ]
        if parent_key in _TRACE_REFERENCE_KEYS and all(
            isinstance(item, str) for item in remapped
        ):
            return list(dict.fromkeys(remapped))
        return remapped
    return value


def _text_blob(value: Any) -> str:
    if isinstance(value, dict):
        return " ".join(_text_blob(nested) for nested in value.values())
    if isinstance(value, (list, tuple)):
        return " ".join(_text_blob(nested) for nested in value)
    return str(value or "")


def _candidate_kind(value: Dict[str, Any]) -> str:
    raw = (
        value.get("kind")
        or value.get("type")
        or value.get("primitive_kind")
        or value.get("geometry_kind")
        or value.get("primitive")
        or value.get("shape")
        or value.get("selected_geometry")
    )
    return str(raw or "").strip().lower()


def _curve_hint_text(item: Dict[str, Any]) -> str:
    geom = _pixel_geometry(item)
    fields = [
        item.get("primitive_hint"),
        item.get("geometry_hint"),
        item.get("selected_geometry"),
        item.get("semantic_type"),
        item.get("type"),
        item.get("label"),
        item.get("kind"),
        geom.get("primitive_hint"),
        geom.get("geometry_hint"),
        geom.get("selected_geometry"),
        item.get("evidence"),
    ]
    return _text_blob(fields).lower()


def _curve_fit_threshold(item: Dict[str, Any], fallback: float = 2.5) -> float:
    explicit = _number(
        item.get("fit_error_tolerance_px")
        or item.get("max_fit_error_px")
        or _pixel_geometry(item).get("fit_error_tolerance_px")
        or _pixel_geometry(item).get("max_fit_error_px")
    )
    if explicit and explicit > 0:
        return explicit
    bbox = _normalize_bbox(item.get("pixel_bbox") or item.get("bbox"))
    if not bbox:
        return fallback
    diagonal = math.hypot(bbox[2] - bbox[0], bbox[3] - bbox[1])
    return max(fallback, diagonal * 0.015)


def _accept_curve_candidate(candidate: Dict[str, Any],
                            item: Dict[str, Any],
                            explicit_geometry: bool = False) -> bool:
    confidence = _confidence(candidate.get("confidence"))
    if confidence is not None and confidence < 0.6:
        return False
    fit_error = _number(
        candidate.get("fit_error_px")
        or candidate.get("rms_error_px")
        or candidate.get("max_error_px")
        or candidate.get("residual_px")
    )
    if fit_error is None:
        return explicit_geometry or confidence is not None
    return fit_error <= _curve_fit_threshold(item)


def _solve_linear_system(matrix: List[List[float]], vector: List[float]) -> Optional[List[float]]:
    n = len(vector)
    aug = [row[:] + [vector[index]] for index, row in enumerate(matrix)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda row: abs(aug[row][col]))
        if abs(aug[pivot][col]) < 1e-12:
            return None
        if pivot != col:
            aug[col], aug[pivot] = aug[pivot], aug[col]
        scale = aug[col][col]
        for j in range(col, n + 1):
            aug[col][j] /= scale
        for row in range(n):
            if row == col:
                continue
            factor = aug[row][col]
            if abs(factor) < 1e-12:
                continue
            for j in range(col, n + 1):
                aug[row][j] -= factor * aug[col][j]
    return [aug[row][n] for row in range(n)]


def _ellipse_fit_from_points(points: Sequence[Sequence[float]],
                             max_error_px: float) -> Optional[Dict[str, Any]]:
    clean = [p for p in (_point(point) for point in points) if p]
    if len(clean) < 5:
        return None
    mean_x = sum(point[0] for point in clean) / len(clean)
    mean_y = sum(point[1] for point in clean) / len(clean)
    span = max(
        max(abs(point[0] - mean_x), abs(point[1] - mean_y)) for point in clean
    )
    if span <= 1e-6:
        return None
    rows = []
    for x, y in clean:
        u = (x - mean_x) / span
        v = (y - mean_y) / span
        rows.append([u * u, u * v, v * v, u, v])
    normal = [[0.0 for _ in range(5)] for _ in range(5)]
    rhs = [0.0 for _ in range(5)]
    for row in rows:
        for i in range(5):
            rhs[i] += row[i]
            for j in range(5):
                normal[i][j] += row[i] * row[j]
    solved = _solve_linear_system(normal, rhs)
    if not solved:
        return None
    a, b, c, d, e = solved
    q11 = a
    q12 = b / 2.0
    q22 = c
    det = q11 * q22 - q12 * q12
    if det <= 1e-12:
        return None
    center_u = -0.5 * (q22 * d - q12 * e) / det
    center_v = -0.5 * (-q12 * d + q11 * e) / det
    constant = (
        q11 * center_u * center_u
        + 2.0 * q12 * center_u * center_v
        + q22 * center_v * center_v
        + d * center_u
        + e * center_v
        - 1.0
    )
    rhs_centered = -constant
    trace = q11 + q22
    discriminant = max(0.0, (q11 - q22) * (q11 - q22) + 4.0 * q12 * q12)
    root = math.sqrt(discriminant)
    eig1 = (trace + root) / 2.0
    eig2 = (trace - root) / 2.0
    if eig1 <= 1e-12 or eig2 <= 1e-12 or rhs_centered <= 1e-12:
        return None
    len1 = math.sqrt(rhs_centered / eig1)
    len2 = math.sqrt(rhs_centered / eig2)

    def eigenvector(eig: float) -> List[float]:
        if abs(q12) > 1e-12:
            vx, vy = q12, eig - q11
        elif q11 <= q22:
            vx, vy = 1.0, 0.0
        else:
            vx, vy = 0.0, 1.0
        length = math.hypot(vx, vy)
        if length <= 1e-12:
            return [1.0, 0.0]
        return [vx / length, vy / length]

    if len1 >= len2:
        major_len, minor_len = len1, len2
        major_vec_unit = eigenvector(eig1)
    else:
        major_len, minor_len = len2, len1
        major_vec_unit = eigenvector(eig2)
    if major_len <= 1e-9 or minor_len <= 1e-9:
        return None
    center = [mean_x + center_u * span, mean_y + center_v * span]
    major_axis = [major_vec_unit[0] * major_len * span, major_vec_unit[1] * major_len * span]
    minor_ratio = minor_len / major_len
    if minor_ratio <= 0.0 or minor_ratio > 1.0:
        return None
    axis_angle = math.atan2(major_vec_unit[1], major_vec_unit[0])
    cos_a = math.cos(axis_angle)
    sin_a = math.sin(axis_angle)

    def param_angle(point: Sequence[float]) -> float:
        dx = (float(point[0]) - center[0]) / span
        dy = (float(point[1]) - center[1]) / span
        local_major = (dx * cos_a + dy * sin_a) / major_len
        local_minor = (-dx * sin_a + dy * cos_a) / minor_len
        return math.degrees(math.atan2(local_minor, local_major))

    residuals = []
    for point in clean:
        dx = (point[0] - center[0]) / span
        dy = (point[1] - center[1]) / span
        local_major = (dx * cos_a + dy * sin_a) / major_len
        local_minor = (-dx * sin_a + dy * cos_a) / minor_len
        radial_error = abs(math.sqrt(local_major * local_major + local_minor * local_minor) - 1.0)
        residuals.append(radial_error * major_len * span)
    rms_error = math.sqrt(sum(error * error for error in residuals) / len(residuals))
    if rms_error > max_error_px:
        return None
    return {
        "center": center,
        "major_axis": major_axis,
        "radius_ratio": minor_ratio,
        "start_angle": param_angle(clean[0]),
        "end_angle": param_angle(clean[-1]),
        "fit_error_px": rms_error,
        "source": "polyline_fit",
    }


def _confidence(value: Any) -> Optional[float]:
    try:
        confidence = float(value)
    except Exception:
        return None
    if confidence < 0.0 or confidence > 1.0:
        return None
    return confidence


def _evidence(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, list):
        return {"items": value}
    if value is None:
        return {}
    text = str(value).strip()
    return {"text": text} if text else {}


def _iter_spec_items(spec: Dict[str, Any]) -> Iterable[Tuple[str, Dict[str, Any]]]:
    for section in ("features", "geometry", "annotations", "tables"):
        raw = spec.get(section, [])
        if not isinstance(raw, list):
            continue
        for item in raw:
            if isinstance(item, dict):
                yield section, item


def _raw_items_for_section(spec: Dict[str, Any], section: str) -> List[Dict[str, Any]]:
    raw = spec.get(section, [])
    return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []


def _normalize_component_hypotheses(spec: Dict[str, Any],
                                    image_width: int,
                                    image_height: int,
                                    trace: Optional[Dict[str, Any]] = None) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    raw_hypotheses = spec.get("component_hypotheses", [])
    errors: List[Dict[str, Any]] = []
    normalized: List[Dict[str, Any]] = []
    if raw_hypotheses in (None, ""):
        return normalized, errors
    if not isinstance(raw_hypotheses, list):
        return normalized, [{"path": "component_hypotheses", "errors": ["component_hypotheses must be a list"]}]
    seen = set()
    for index, raw in enumerate(raw_hypotheses):
        if not isinstance(raw, dict):
            errors.append({"path": f"component_hypotheses[{index}]", "errors": ["hypothesis must be an object"], "item": raw})
            continue
        original_raw = raw
        raw, coordinate_errors = _normalize_item_coordinate_frame(raw, trace)
        item_errors: List[str] = []
        item_errors.extend(coordinate_errors)
        hyp_id = str(raw.get("id") or f"component_hypothesis_{index + 1}").strip()
        if hyp_id in seen:
            item_errors.append(f"duplicate id {hyp_id}")
        seen.add(hyp_id)
        label = str(raw.get("label") or raw.get("type") or raw.get("name") or "").strip()
        if not label:
            item_errors.append("label/type is required")
        confidence = _confidence(raw.get("confidence"))
        if confidence is None:
            item_errors.append("confidence must be a number in [0, 1]")
            confidence = 0.0
        evidence = raw.get("evidence")
        if not evidence:
            item_errors.append("evidence is required")
        missing = raw.get("missing_evidence", [])
        if missing is None:
            missing = []
        if not isinstance(missing, list):
            item_errors.append("missing_evidence must be a list when provided")
            missing = []
        bbox = _normalize_bbox(raw.get("pixel_bbox") or raw.get("bbox"))
        if bbox and image_width > 0 and image_height > 0 and not _bbox_in_image(bbox, image_width, image_height):
            item_errors.append("pixel_bbox is outside image bounds")
        if item_errors:
            errors.append({
                "path": f"component_hypotheses.{hyp_id or index}",
                "errors": item_errors,
                "item": original_raw,
            })
            continue
        normalized.append({
            **raw,
            "id": hyp_id,
            "label": label,
            "confidence": round(float(confidence), 4),
            "evidence": evidence,
            "missing_evidence": [str(item) for item in missing],
            **({"pixel_bbox": bbox} if bbox else {}),
        })
    return normalized, errors


def _load_trace(database: CADDatabase, image_id: str) -> Optional[Dict[str, Any]]:
    ensure_understanding_schema(database)
    scope = current_scope(database)
    with database._conn() as conn:
        row = conn.execute('''
            SELECT *
            FROM cad_image_traces
            WHERE image_id = ? AND workspace_id = ? AND drawing_id = ?
              AND conversation_id = ? AND thread_id = ?
        ''', (
            image_id,
            scope["workspace_id"],
            scope["drawing_id"],
            scope["conversation_id"],
            scope["thread_id"],
        )).fetchone()
    if not row:
        return None
    item = dict(row)
    item["calibration"] = decode_json(item.get("calibration"), {})
    item["spec"] = decode_json(item.get("spec_json"), {})
    item["warnings"] = decode_json(item.get("warnings"), [])
    return item


def _latest_trace(database: CADDatabase) -> Optional[Dict[str, Any]]:
    ensure_understanding_schema(database)
    scope = current_scope(database)
    with database._conn() as conn:
        row = conn.execute('''
            SELECT *
            FROM cad_image_traces
            WHERE workspace_id = ? AND drawing_id = ?
              AND conversation_id = ? AND thread_id = ?
            ORDER BY created_at DESC
            LIMIT 1
        ''', (
            scope["workspace_id"],
            scope["drawing_id"],
            scope["conversation_id"],
            scope["thread_id"],
        )).fetchone()
    if not row:
        return None
    item = dict(row)
    item["calibration"] = decode_json(item.get("calibration"), {})
    item["spec"] = decode_json(item.get("spec_json"), {})
    item["warnings"] = decode_json(item.get("warnings"), [])
    return item


def prepare_image_trace(image_path: str,
                        domain: str = "mechanical",
                        tile_size: int = 768,
                        tile_overlap: float = 0.2,
                        database: Optional[CADDatabase] = None) -> ToolResult:
    """Prepare a single external image for Agent-side VLM tracing."""
    try:
        source = image_artifacts.input_path(image_path)
        if source.suffix.lower() not in SUPPORTED_IMAGE_SUFFIXES:
            raise ImageAccessError("Unsupported image type for tracing.")
        folder = image_artifacts.output_directory(image_artifacts.output_directory() / "cad_image_traces")
        original = ImageFile.capture(source, inputs=True)
        image, normalized_width, normalized_height = _normalize(original)
        image_id = stable_id("img", str(source), original.digest.hex(), normalized_width, normalized_height)
        target = folder / f"{image_id}_normalized{'.png' if image is not None else '.bmp'}"
        with cad_export.staging_path(target) as staged:
            batch = cad_export.ImageBatch(staged, target)
            normalized_image = _render_trace(batch, staged, original, image)
            tiles = _build_tiles(
                batch, staged, image, normalized_width, normalized_height,
                tile_size=max(128, min(int(tile_size or 768), 4096)),
                tile_overlap=max(0.0, min(float(tile_overlap or 0.2), 0.8)),
            )
            original.check()
            files = batch.publish()
        files["source"] = original
        vision_artifacts = _trace_artifacts(files)
    except (OSError, ValueError, RuntimeError, SyntaxError) as exc:
        return error_result(str(exc), next_tools=["prepare_image_trace"])
    warnings = tiles.get("warnings", [])
    db = get_db(database)
    ensure_understanding_schema(db)
    scope = current_scope(db)
    with db._conn() as conn:
        conn.execute('''
            INSERT OR REPLACE INTO cad_image_traces
                (image_id, image_path, normalized_image_path, tile_index_path,
                 image_width, image_height, domain, units, calibration,
                 spec_json, warnings, workspace_id, drawing_id,
                 conversation_id, thread_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            image_id,
            str(source),
            normalized_image,
            tiles.get("tile_index_path", ""),
            normalized_width,
            normalized_height,
            str(domain or "mechanical"),
            "",
            json_text({}),
            json_text({}),
            json_text(warnings),
            scope["workspace_id"],
            scope["drawing_id"],
            scope["conversation_id"],
            scope["thread_id"],
        ))
    image_evidence.register(scope, "trace", image_id, files)
    return ok_result(
        "Prepared image trace input for Agent-side VLM extraction.",
        data={
            "image_id": image_id,
            "image_path": str(source),
            "normalized_image_path": normalized_image,
            "tile_index_path": tiles.get("tile_index_path", ""),
            "image": {"width": normalized_width, "height": normalized_height},
            "domain": str(domain or "mechanical"),
            "vision_artifacts": vision_artifacts,
            "tiles": tiles.get("tiles", []),
            "attention_strategy": {
                "mode": "global_then_local",
                "global_pass": "Use the normalized image for layout, views, and repeated structure.",
                "local_pass": "Call get_trace_source_image(tile_id=...) for fine linework before emitting an item.",
                "reconcile": "Return tile-local evidence with source_ref; validation rebases it to image-global pixels.",
            },
            "coordinate_contract": {
                "global": {"coordinate_space": "image_global", "origin": "top_left"},
                "tile": {
                    "source_ref": {
                        "artifact_role": "tile",
                        "tile_id": "T001",
                        "coordinate_space": "tile_local",
                    },
                    "origin": "tile_top_left",
                    "normalization": "validator_rebases_to_image_global",
                },
            },
            "vlm_contract": "Use prompt copy_drawing_from_image and return ImageDrawingSpec/v1 JSON.",
        },
        warnings=warnings,
        next_tools=["get_trace_source_image", "prepare_visual_semantic_context", "copy_drawing_from_image", "validate_image_drawing_spec", "submit_image_drawing_spec"],
    )


def validate_image_drawing_spec(spec: Any,
                                image_id: Optional[str] = None,
                                database: Optional[CADDatabase] = None) -> ToolResult:
    """Validate ImageDrawingSpec/v1 before CADPlan compilation."""
    db = get_db(database)
    trace = _load_trace(db, image_id) if image_id else None
    if image_id and not trace:
        return error_result(f"Unknown image trace: {image_id}", next_tools=["prepare_image_trace"])
    if isinstance(spec, str):
        try:
            spec = json.loads(spec)
        except Exception as exc:
            return error_result(f"spec is not valid JSON: {exc}")
    if not isinstance(spec, dict):
        return error_result("spec must be a JSON object.")
    # Structural errors describe a spec that is fundamentally malformed
    # (wrong schema, missing sections, broken component hypotheses). They fail
    # the whole spec. Per-item errors only drop the offending item so the rest
    # of a good-faith VLM spec can still be compiled (partial success).
    structural_errors: List[Dict[str, Any]] = []
    item_errors_list: List[Dict[str, Any]] = []
    warnings: List[str] = []
    if spec.get("schema_version") != "ImageDrawingSpec/v1":
        structural_errors.append({"path": "schema_version", "message": "schema_version must be ImageDrawingSpec/v1."})
    domain = str(spec.get("domain") or "").strip().lower()
    if not domain:
        structural_errors.append({"path": "domain", "message": "domain is required."})
    elif domain != "mechanical":
        warnings.append(f"Domain {domain!r} is accepted but v1 is optimized for mechanical drawings.")
    for section in ("features", "geometry", "annotations", "tables", "uncertainties"):
        if section not in spec:
            structural_errors.append({"path": section, "message": f"{section} is required."})
        elif not isinstance(spec.get(section), list):
            structural_errors.append({"path": section, "message": f"{section} must be a list."})
    width = int((trace or {}).get("image_width") or 0)
    height = int((trace or {}).get("image_height") or 0)
    tiles_by_id = _trace_tiles_by_id(trace)
    available_tile_ids = set(tiles_by_id)
    raw_inspected_tiles = spec.get("inspected_tiles", [])
    inspected_tiles: List[str] = []
    if raw_inspected_tiles in (None, ""):
        raw_inspected_tiles = []
    if not isinstance(raw_inspected_tiles, list):
        structural_errors.append({"path": "inspected_tiles", "message": "inspected_tiles must be a list when provided."})
    else:
        inspected_tiles = list(dict.fromkeys(
            str(value or "").strip().upper() for value in raw_inspected_tiles if str(value or "").strip()
        ))
        unknown_inspected = [tile_id for tile_id in inspected_tiles if available_tile_ids and tile_id not in available_tile_ids]
        if unknown_inspected:
            structural_errors.append({
                "path": "inspected_tiles",
                "message": f"unknown prepared tile IDs: {unknown_inspected}",
            })
    component_hypotheses, component_errors = _normalize_component_hypotheses(
        spec, width, height, trace=trace
    )
    structural_errors.extend(component_errors)
    valid_items_by_id: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    deduplication_aliases: Dict[str, str] = {}
    deduplication_events: List[Dict[str, Any]] = []
    normalized_items: Dict[str, List[Dict[str, Any]]] = {
        "features": [],
        "geometry": [],
        "annotations": [],
        "tables": [],
    }
    normalized_calibration_candidates: List[Dict[str, Any]] = []
    raw_calibration_candidates = spec.get("calibration_candidates", [])
    if isinstance(raw_calibration_candidates, list):
        for index, raw_candidate in enumerate(raw_calibration_candidates):
            if not isinstance(raw_candidate, dict):
                item_errors_list.append({
                    "path": f"calibration_candidates[{index}]",
                    "errors": ["calibration candidate must be an object"],
                    "item": raw_candidate,
                })
                continue
            normalized_candidate, coordinate_errors = _normalize_item_coordinate_frame(raw_candidate, trace)
            if coordinate_errors:
                item_errors_list.append({
                    "path": f"calibration_candidates[{index}]",
                    "errors": coordinate_errors,
                    "item": raw_candidate,
                })
                continue
            normalized_calibration_candidates.append(normalized_candidate)
    elif raw_calibration_candidates not in (None, ""):
        structural_errors.append({
            "path": "calibration_candidates",
            "message": "calibration_candidates must be a list.",
        })
    for section, raw in _iter_spec_items(spec):
        original_raw = raw
        raw, coordinate_errors = _normalize_item_coordinate_frame(raw, trace)
        item_errors: List[str] = []
        item_errors.extend(coordinate_errors)
        item_id = str(raw.get("id") or "").strip()
        kind = str(raw.get("kind") or raw.get("type") or "").strip().lower()
        if not item_id:
            item_errors.append("id is required")
        if kind not in SUPPORTED_KINDS:
            item_errors.append(f"kind must be one of {sorted(SUPPORTED_KINDS)}")
        if section == "features" and kind not in FEATURE_KINDS:
            item_errors.append(f"features item kind {kind!r} must describe a fidelity-critical feature")
        if section == "geometry" and kind not in GEOMETRY_KINDS:
            item_errors.append(f"geometry item kind {kind!r} is not geometric")
        if section == "annotations" and kind not in ANNOTATION_KINDS:
            item_errors.append(f"annotations item kind {kind!r} is not an annotation")
        if section == "tables" and kind not in TABLE_KINDS:
            item_errors.append(f"tables item kind {kind!r} must be table")
        confidence = _confidence(raw.get("confidence"))
        if confidence is None:
            item_errors.append("confidence must be a number in [0, 1]")
            confidence = 0.0
        bbox = _normalize_bbox(raw.get("pixel_bbox") or raw.get("bbox"))
        pixel_geometry = raw.get("pixel_geometry")
        if not bbox and not pixel_geometry:
            item_errors.append("one of pixel_bbox or pixel_geometry is required")
        if bbox and width > 0 and height > 0 and not _bbox_in_image(bbox, width, height):
            item_errors.append("pixel_bbox is outside image bounds")
        evidence = _evidence(raw.get("evidence"))
        if not evidence:
            item_errors.append("evidence is required")
        if kind == "chamfered_rectangle" and not (
            raw.get("chamfers") or raw.get("chamfer_points") or (isinstance(pixel_geometry, dict) and pixel_geometry.get("vertices"))
        ):
            item_errors.append("chamfered_rectangle requires chamfers, chamfer_points, or explicit vertices")
        if kind == "filleted_rectangle" and not (
            raw.get("fillets") or raw.get("radius") or raw.get("radii") or (isinstance(pixel_geometry, dict) and pixel_geometry.get("segments"))
        ):
            item_errors.append("filleted_rectangle requires fillets/radius/radii or explicit arc segments")
        if kind == "ellipse_arc":
            has_params = isinstance(pixel_geometry, dict) and (
                pixel_geometry.get("center")
                and (pixel_geometry.get("major_axis") or pixel_geometry.get("major_vector"))
                and (pixel_geometry.get("radius_ratio") or pixel_geometry.get("minor_ratio") or pixel_geometry.get("axis_ratio"))
                and (pixel_geometry.get("start_angle") is not None or pixel_geometry.get("start_parameter") is not None)
                and (pixel_geometry.get("end_angle") is not None or pixel_geometry.get("end_parameter") is not None)
            )
            has_fit_points = isinstance(pixel_geometry, dict) and (
                pixel_geometry.get("points") or pixel_geometry.get("vertices") or pixel_geometry.get("samples")
            )
            has_candidates = bool(
                raw.get("geometry_candidates")
                or (isinstance(pixel_geometry, dict) and pixel_geometry.get("geometry_candidates"))
            )
            if not (has_params or has_fit_points or has_candidates):
                item_errors.append(
                    "ellipse_arc requires explicit ellipse parameters, fit points, or geometry_candidates"
                )
        if kind in {"paired_ellipse_arcs", "bulkhead"}:
            curves = pixel_geometry.get("curves") if isinstance(pixel_geometry, dict) else None
            candidates = raw.get("geometry_candidates") or (pixel_geometry.get("geometry_candidates") if isinstance(pixel_geometry, dict) else None)
            if not (isinstance(curves, list) and len(curves) >= 2) and not candidates:
                item_errors.append(f"{kind} requires two ellipse arc curves or geometry_candidates")
        if kind == "pattern":
            members = raw.get("members") or raw.get("member_ids") or raw.get("instances")
            if not members:
                item_errors.append("pattern requires members/member_ids/instances so repeated features are not flattened")
        candidate = {
            **raw,
            "id": item_id,
            "kind": kind,
            "confidence": round(float(confidence), 4),
            "pixel_bbox": bbox,
            "evidence": evidence,
        }
        canonical: Optional[Dict[str, Any]] = None
        if not item_errors and item_id:
            existing_id = valid_items_by_id.get(item_id)
            if existing_id is not None:
                existing_section, existing_item = existing_id
                if (
                    existing_section == section
                    and _trace_items_have_overlapping_tile_provenance(
                        existing_item, candidate, tiles_by_id
                    )
                    and _trace_geometry_equivalent(existing_item, candidate)
                    and _trace_semantics_compatible(existing_item, candidate)
                ):
                    canonical = existing_item
                else:
                    item_errors.append(f"duplicate id {item_id}")
            else:
                canonical = _find_equivalent_trace_item(
                    section,
                    candidate,
                    normalized_items[section],
                    tiles_by_id,
                )
        if item_errors:
            item_errors_list.append({
                "path": f"{section}.{item_id or '<missing>'}",
                "errors": item_errors,
                "item": original_raw,
            })
        elif canonical is not None:
            canonical_id = str(canonical.get("id") or "")
            _merge_trace_tile_observation(canonical, candidate)
            if item_id != canonical_id:
                deduplication_aliases[item_id] = canonical_id
            valid_items_by_id[item_id] = (section, canonical)
            deduplication_events.append({
                "section": section,
                "canonical_id": canonical_id,
                "observation_id": item_id,
                "source_tile_ids": _trace_item_tile_ids(candidate),
            })
        else:
            normalized_items[section].append(candidate)
            valid_items_by_id[item_id] = (section, candidate)

    existing_deduplication = spec.get("deduplication")
    if not isinstance(existing_deduplication, dict):
        existing_deduplication = {}
    existing_aliases = existing_deduplication.get("id_aliases")
    effective_aliases: Dict[str, str] = {
        str(alias): str(canonical)
        for alias, canonical in (
            existing_aliases.items() if isinstance(existing_aliases, dict) else []
        )
        if str(alias) and str(canonical)
    }
    effective_aliases.update(deduplication_aliases)
    if effective_aliases:
        normalized_items = {
            section: [
                _remap_trace_references(item, effective_aliases)
                for item in items
            ]
            for section, items in normalized_items.items()
        }
    normalized_relations = _remap_trace_references(
        spec.get("relations", []), effective_aliases
    )
    valid_count = sum(len(items) for items in normalized_items.values())
    all_errors = structural_errors + item_errors_list
    # Hard-fail only when the spec is structurally broken, or when not a single
    # item survived validation (nothing usable to compile). Otherwise keep the
    # valid items and report the rejected ones as warnings.
    if structural_errors or (item_errors_list and valid_count == 0):
        return error_result(
            f"ImageDrawingSpec validation failed for {len(all_errors)} item(s).",
            data={
                "errors": all_errors,
                "structural_errors": structural_errors,
                "rejected_items": item_errors_list,
                "image_id": image_id,
                "valid_items": {
                    **normalized_items,
                    "component_hypotheses": component_hypotheses,
                },
            },
            warnings=warnings,
            next_tools=["copy_drawing_from_image", "validate_image_drawing_spec"],
        )
    if item_errors_list:
        preview = "; ".join(
            f"{err['path']}: {', '.join(err['errors'])}" for err in item_errors_list[:3]
        ) + ("..." if len(item_errors_list) > 3 else "")
        warnings.append(
            f"Accepted {valid_count} item(s); rejected {len(item_errors_list)} invalid item(s): {preview}"
        )
    if deduplication_events:
        warnings.append(
            "Merged "
            f"{len(deduplication_events)} equivalent observation(s) from "
            "overlapping tiles after image-global coordinate normalization; "
            "explicit observation IDs and source provenance were retained."
        )
    observed_tile_ids_set = set()
    for items in [
        *normalized_items.values(),
        component_hypotheses,
        normalized_calibration_candidates,
    ]:
        for item in items:
            observed_tile_ids_set.update(_trace_item_tile_ids(item))
    observed_tile_ids = sorted(observed_tile_ids_set)
    missing_coverage = [tile_id for tile_id in observed_tile_ids if tile_id not in inspected_tiles]
    if missing_coverage:
        warnings.append(
            "Tile-local evidence was accepted, but inspected_tiles does not list "
            f"{missing_coverage}; add them so local attention coverage is auditable."
        )
    deduplication = dict(existing_deduplication)
    if effective_aliases or deduplication_events or deduplication:
        existing_events = deduplication.get("events")
        if not isinstance(existing_events, list):
            existing_events = []
        merged_events = [
            *[event for event in existing_events if isinstance(event, dict)],
            *deduplication_events,
        ]
        deduplication.update({
            "schema_version": "ImageTraceDeduplication/v1",
            "coordinate_space": "image_global",
            "tolerance_px": TRACE_TILE_DEDUPLICATION_TOLERANCE_PX,
            "merged_observation_count": len(merged_events),
            "id_aliases": effective_aliases,
            "events": merged_events,
        })
    normalized = {
        **spec,
        "domain": domain,
        "inspected_tiles": inspected_tiles,
        "calibration_candidates": normalized_calibration_candidates,
        "features": normalized_items["features"],
        "geometry": normalized_items["geometry"],
        "annotations": normalized_items["annotations"],
        "tables": normalized_items["tables"],
        "relations": normalized_relations,
        "component_hypotheses": component_hypotheses,
        **({"deduplication": deduplication} if deduplication else {}),
    }
    return ok_result(
        f"Validated ImageDrawingSpec/v1 ({valid_count} item(s)"
        + (f"; {len(item_errors_list)} rejected" if item_errors_list else "")
        + ").",
        data={
            "spec": normalized,
            "image_id": image_id,
            "rejected_items": item_errors_list,
        },
        warnings=warnings,
        next_tools=["submit_image_drawing_spec", "compile_image_spec_to_cad_plan"],
    )


def _dimension_calibration(spec: Dict[str, Any],
                           image_width: int,
                           scale_mode: str) -> Tuple[Dict[str, Any], List[str]]:
    warnings: List[str] = []
    if str(scale_mode or "").lower() == "default_width":
        scale = DEFAULT_TARGET_WIDTH / max(float(image_width or 1), 1.0)
        return {
            "scale": scale,
            "source": "default_width",
            "units": spec.get("units") or "mm",
            "target_width": DEFAULT_TARGET_WIDTH,
        }, [
            "No reliable dimension calibration was requested; image width maps to 1000 drawing units."
        ]
    candidates = spec.get("calibration_candidates") or []
    ratios: List[float] = []
    used = []
    if isinstance(candidates, list):
        for item in candidates:
            if not isinstance(item, dict):
                continue
            confidence = _confidence(item.get("confidence"))
            if confidence is not None and confidence < 0.65:
                continue
            value = item.get("value") or item.get("measured_value") or item.get("actual_value")
            pixel_distance = item.get("pixel_distance")
            if pixel_distance is None and isinstance(item.get("pixel_points"), list) and len(item["pixel_points"]) >= 2:
                p1 = _point(item["pixel_points"][0])
                p2 = _point(item["pixel_points"][1])
                if p1 and p2:
                    pixel_distance = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
            try:
                value_f = float(value)
                pixel_f = float(pixel_distance)
            except Exception:
                continue
            if value_f > 0.0 and pixel_f > 0.0:
                ratios.append(value_f / pixel_f)
                used.append(item)
    if ratios:
        avg = sum(ratios) / len(ratios)
        max_delta = max(abs(ratio - avg) / avg for ratio in ratios) if avg > 0 else 0.0
        if max_delta <= 0.02:
            return {
                "scale": avg,
                "source": "dimension_first",
                "units": spec.get("units") or "mm",
                "candidate_count": len(used),
                "candidates": used,
            }, warnings
        warnings.append("Dimension calibration candidates conflict by more than 2%; using default image-width scale.")
    else:
        warnings.append("No reliable dimension calibration candidates found; using default image-width scale.")
    scale = DEFAULT_TARGET_WIDTH / max(float(image_width or 1), 1.0)
    return {
        "scale": scale,
        "source": "default_width",
        "units": spec.get("units") or "mm",
        "target_width": DEFAULT_TARGET_WIDTH,
    }, warnings


def submit_image_drawing_spec(image_id: str,
                              spec: Any,
                              source_model: str = "unknown",
                              prompt_version: str = "copy_drawing_from_image/v1",
                              database: Optional[CADDatabase] = None) -> ToolResult:
    """Validate and persist an Agent-side VLM ImageDrawingSpec."""
    db = get_db(database)
    trace = _load_trace(db, image_id)
    if not trace:
        return error_result(f"Unknown image trace: {image_id}", next_tools=["prepare_image_trace"])
    validation = validate_image_drawing_spec(spec, image_id=image_id, database=db)
    if not validation.get("ok"):
        return validation
    normalized = validation["data"]["spec"]
    calibration, calibration_warnings = _dimension_calibration(
        normalized,
        int(trace.get("image_width") or 0),
        "dimension_first",
    )
    warnings = sorted(set(validation.get("warnings", []) + calibration_warnings))
    payload = {
        **normalized,
        "source_model": source_model,
        "prompt_version": prompt_version,
        "submitted_at": now_iso(),
    }
    scope = current_scope(db)
    with db._conn() as conn:
        conn.execute('''
            UPDATE cad_image_traces
            SET units = ?, calibration = ?, spec_json = ?, warnings = ?
            WHERE image_id = ? AND workspace_id = ? AND drawing_id = ?
              AND conversation_id = ? AND thread_id = ?
        ''', (
            str(normalized.get("units") or calibration.get("units") or ""),
            json_text(calibration),
            json_text(payload),
            json_text(warnings),
            image_id,
            scope["workspace_id"],
            scope["drawing_id"],
            scope["conversation_id"],
            scope["thread_id"],
        ))
    return ok_result(
        "Stored ImageDrawingSpec for CADPlan compilation.",
        data={"image_id": image_id, "spec": payload, "calibration": calibration},
        warnings=warnings,
        next_tools=["compile_image_spec_to_cad_plan", "validate_image_fidelity_contract"],
    )


def prepare_visual_semantic_context(image_id: Optional[str] = None,
                                    spec: Optional[Dict[str, Any]] = None,
                                    database: Optional[CADDatabase] = None) -> ToolResult:
    """Build a structured VLM input packet for open-vocabulary component recognition."""
    db = get_db(database)
    trace = _load_trace(db, image_id) if image_id else _latest_trace(db)
    if not trace:
        return error_result(
            "No image trace is available for visual semantic context.",
            data={"image_id": image_id},
            next_tools=["prepare_image_trace"],
        )
    spec_data = spec if isinstance(spec, dict) else (trace.get("spec") or {})
    warnings: List[str] = []
    files = image_evidence.lookup(current_scope(db), "trace", trace["image_id"])
    try:
        image_evidence.require(files, "source", trace.get("image_path"))
        normalized_path = image_evidence.require(files, "normalized", trace.get("normalized_image_path")).path
        image_evidence.require(files, "index", trace.get("tile_index_path"))
        artifacts = _trace_artifacts(files)
        tile_index = _load_tile_index(trace)
        if not tile_index.get("tiles"):
            raise ImageAccessError("Unverified trace index. Prepare the trace again.")
        for tile in tile_index["tiles"]:
            if tile.get("image_path"):
                image_evidence.require(files, f"tile:{tile['tile_id']}", tile["image_path"])
    except ImageAccessError as exc:
        return error_result(str(exc), next_tools=["prepare_image_trace"])
    prepared_tiles = [
        tile for tile in tile_index.get("tiles", []) if isinstance(tile, dict)
    ]

    sections = {
        section: len(_raw_items_for_section(spec_data, section))
        for section in ("features", "geometry", "annotations", "tables", "component_hypotheses")
    }
    return ok_result(
        "Prepared visual semantic context for Agent-side VLM recognition.",
        data={
            "schema_version": "VisualSemanticContext/v1",
            "image_id": trace.get("image_id"),
            "image": {
                "width": int(trace.get("image_width") or 0),
                "height": int(trace.get("image_height") or 0),
                "normalized_image_path": str(normalized_path) if normalized_path else "",
                "tile_index_path": trace.get("tile_index_path") or "",
                "tiles": prepared_tiles,
            },
            "vision_artifacts": artifacts,
            "existing_spec_summary": sections,
            "vlm_tasks": [
                "Inspect the normalized image for global mechanical layout and view type.",
                "Select relevant tile IDs and call get_trace_source_image(tile_id=...) to inspect real local crops before resolving dense or fine linework.",
                "Use high_contrast and edges artifacts as auxiliary evidence; do not substitute them for local source crops.",
                "Return top-k open-vocabulary component_hypotheses with evidence and missing_evidence.",
                "Keep uncertain or ambiguous component names as *_like hypotheses rather than forced labels.",
            ],
            "output_contract": {
                "target": "ImageDrawingSpec/v1.component_hypotheses",
                "required_fields": ["id", "label", "confidence", "evidence"],
                "optional_fields": ["pixel_bbox", "missing_evidence", "related_feature_ids", "view_type"],
                "tile_evidence": "Tile-local observations require source_ref with artifact_role=tile, exact tile_id, and coordinate_space=tile_local.",
                "label_policy": "Use open-vocabulary labels such as flange_like_component, bushing_or_hub_like_component, cover_like_component, bracket_like_component, shaft_like_component.",
                "evidence_policy": "Every hypothesis must cite visible drawing evidence and name missing evidence when the view is partial or ambiguous.",
            },
        },
        warnings=warnings,
        next_tools=["get_trace_source_image", "recognize_components_from_image", "copy_drawing_from_image", "validate_image_drawing_spec"],
    )


def _trace_context(database: CADDatabase,
                   image_id: Optional[str],
                   spec: Optional[Dict[str, Any]],
                   units: str,
                   scale_mode: str) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any], Dict[str, Any], List[str]]:
    trace = _load_trace(database, image_id) if image_id else _latest_trace(database)
    warnings: List[str] = []
    spec_data = spec or {}
    if not spec_data and trace:
        spec_data = trace.get("spec") or {}
    if not isinstance(spec_data, dict) or not spec_data:
        return trace, {}, {}, ["No ImageDrawingSpec is available; submit_image_drawing_spec first or pass spec."]
    if trace and trace.get("calibration"):
        calibration = dict(trace["calibration"])
    else:
        calibration, cal_warnings = _dimension_calibration(
            spec_data,
            int((trace or {}).get("image_width") or 0),
            scale_mode,
        )
        warnings.extend(cal_warnings)
    calibration["units"] = str(units or calibration.get("units") or spec_data.get("units") or "mm")
    return trace, spec_data, calibration, warnings


def _scale_point(point: Sequence[float],
                 image_height: float,
                 scale: float) -> List[float]:
    return [float(point[0]) * scale, (image_height - float(point[1])) * scale, 0.0]


def _scale_bbox(bbox: BBox,
                image_height: float,
                scale: float) -> Tuple[float, float, float, float]:
    x1, y1, x2, y2 = bbox
    p1 = _scale_point([x1, y2], image_height, scale)
    p2 = _scale_point([x2, y1], image_height, scale)
    return p1[0], p1[1], p2[0], p2[1]


def _pixel_geometry(item: Dict[str, Any]) -> Dict[str, Any]:
    raw = item.get("pixel_geometry")
    return raw if isinstance(raw, dict) else {}


def _layer_for(item: Dict[str, Any]) -> str:
    role = str(item.get("layer_role") or "").lower().strip()
    kind = str(item.get("kind") or "").lower()
    if role and role in DEFAULT_LAYERS:
        return DEFAULT_LAYERS[role]
    if kind in {"hole"}:
        return DEFAULT_LAYERS["hole"]
    if kind == "centerline":
        return DEFAULT_LAYERS["centerline"]
    if kind == "hatch":
        return DEFAULT_LAYERS["hatch"]
    if kind in {"dimension"}:
        return DEFAULT_LAYERS["dimension"]
    if kind in {"text", "leader"}:
        return DEFAULT_LAYERS["text"]
    if kind == "table":
        return DEFAULT_LAYERS["table"]
    return DEFAULT_LAYERS["object"]


def _unique_strings(values: Iterable[Any]) -> List[str]:
    seen = set()
    result = []
    for value in values:
        text = str(value or "").strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def _refs_from_value(value: Any) -> List[str]:
    refs: List[str] = []
    if isinstance(value, str):
        refs.append(value)
    elif isinstance(value, dict):
        for key in (
            "id",
            "member_id",
            "feature_id",
            "geometry_id",
            "boundary_id",
            "ref",
            "ref_id",
            "source_id",
            "target_id",
        ):
            if key in value:
                refs.extend(_refs_from_value(value.get(key)))
                break
        for key in ("ids", "member_ids", "boundary_ids", "members", "boundaries"):
            if key in value:
                refs.extend(_refs_from_value(value.get(key)))
    elif isinstance(value, (list, tuple)):
        for item in value:
            refs.extend(_refs_from_value(item))
    return _unique_strings(refs)


def _refs_from_keys(item: Dict[str, Any], keys: Sequence[str]) -> List[str]:
    refs: List[str] = []
    geom = _pixel_geometry(item)
    for container in (item, geom):
        for key in keys:
            if key in container:
                refs.extend(_refs_from_value(container.get(key)))
    return _unique_strings(refs)


def _number_from_keys(item: Dict[str, Any], keys: Sequence[str]) -> Optional[float]:
    geom = _pixel_geometry(item)
    for container in (item, geom):
        for key in keys:
            value = container.get(key)
            if value is None:
                continue
            try:
                return float(value)
            except Exception:
                continue
    return None


def _point_from_keys(item: Dict[str, Any], keys: Sequence[str]) -> Optional[List[float]]:
    geom = _pixel_geometry(item)
    for container in (item, geom):
        for key in keys:
            point = _point(container.get(key))
            if point:
                return point
    return None


def _points_from_candidate(candidate: Dict[str, Any]) -> List[List[float]]:
    geom = candidate.get("pixel_geometry")
    if not isinstance(geom, dict):
        geom = {}
    for key in ("vertices", "points", "polyline", "samples", "sample_points"):
        points = _points(geom.get(key) or candidate.get(key))
        if points:
            return points
    return []


def _bbox_from_item_or_candidate(item: Dict[str, Any],
                                 candidate: Dict[str, Any]) -> Optional[BBox]:
    return _normalize_bbox(
        candidate.get("pixel_bbox")
        or candidate.get("bbox")
        or item.get("pixel_bbox")
        or item.get("bbox")
    )


def _ellipse_arc_candidate(candidate: Dict[str, Any],
                           item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    geom = candidate.get("pixel_geometry")
    if not isinstance(geom, dict):
        geom = {}
    center = _point(geom.get("center") or candidate.get("center"))
    major = _point(
        geom.get("major_axis")
        or geom.get("major_vector")
        or candidate.get("major_axis")
        or candidate.get("major_vector")
    )
    ratio = _number(
        geom.get("radius_ratio")
        or geom.get("minor_ratio")
        or geom.get("axis_ratio")
        or candidate.get("radius_ratio")
        or candidate.get("minor_ratio")
        or candidate.get("axis_ratio")
    )
    bbox = _bbox_from_item_or_candidate(item, candidate)
    if bbox and (center is None or major is None or ratio is None):
        x1, y1, x2, y2 = bbox
        width = abs(x2 - x1)
        height = abs(y2 - y1)
        center = center or [(x1 + x2) / 2.0, (y1 + y2) / 2.0]
        if major is None:
            if width >= height:
                major = [width / 2.0, 0.0]
            else:
                major = [0.0, height / 2.0]
        if ratio is None and max(width, height) > 0:
            ratio = min(width, height) / max(width, height)
    if center is None or major is None or ratio is None:
        points = _points_from_candidate(candidate)
        if points and _accept_curve_candidate(candidate, item):
            return _ellipse_fit_from_points(points, _curve_fit_threshold(item))
        return None
    start_angle = _number(
        geom.get("start_angle")
        or geom.get("start_parameter")
        or geom.get("start_param")
        or candidate.get("start_angle")
        or candidate.get("start_parameter")
        or candidate.get("start_param")
    )
    end_angle = _number(
        geom.get("end_angle")
        or geom.get("end_parameter")
        or geom.get("end_param")
        or candidate.get("end_angle")
        or candidate.get("end_parameter")
        or candidate.get("end_param")
    )
    if start_angle is None or end_angle is None:
        points = _points_from_candidate(candidate)
        if len(points) >= 2:
            fit = _ellipse_fit_from_points(points, _curve_fit_threshold(item))
            if fit:
                start_angle = fit["start_angle"]
                end_angle = fit["end_angle"]
    if start_angle is None or end_angle is None:
        return None
    if ratio <= 0.0 or ratio > 1.0 or math.hypot(major[0], major[1]) <= 1e-9:
        return None
    explicit = {
        "center": center,
        "major_axis": major,
        "radius_ratio": ratio,
        "start_angle": start_angle,
        "end_angle": end_angle,
    }
    fit_error = _number(candidate.get("fit_error_px") or candidate.get("rms_error_px") or candidate.get("residual_px"))
    if fit_error is not None:
        explicit["fit_error_px"] = fit_error
    return explicit if _accept_curve_candidate(candidate, item, explicit_geometry=True) else None


def _iter_curve_candidates(item: Dict[str, Any]) -> List[Dict[str, Any]]:
    geom = _pixel_geometry(item)
    candidates: List[Dict[str, Any]] = []
    for raw in (
        item.get("geometry_candidates"),
        geom.get("geometry_candidates"),
        item.get("curve_candidates"),
        geom.get("curve_candidates"),
    ):
        if isinstance(raw, list):
            candidates.extend(candidate for candidate in raw if isinstance(candidate, dict))
    for raw in (item.get("selected_geometry"), geom.get("selected_geometry")):
        if isinstance(raw, dict):
            candidates.insert(0, raw)
    return candidates


def _should_attempt_curve_fit(item: Dict[str, Any]) -> bool:
    hint = _curve_hint_text(item)
    tokens = (
        "ellipse",
        "elliptic",
        "ellipse_arc",
        "paired_ellipse",
        "arc",
        "curve",
        "bulkhead",
        "舱壁",
        "椭圆",
        "曲线",
    )
    return any(token in hint for token in tokens) or bool(_iter_curve_candidates(item))


def _ellipse_arcs_for_item(item: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[str]]:
    kind = str(item.get("kind") or "").lower()
    geom = _pixel_geometry(item)
    warnings: List[str] = []
    expected_pair = kind in {"paired_ellipse_arcs", "bulkhead"} or "paired_ellipse" in _curve_hint_text(item)

    explicit_curves = geom.get("curves") or geom.get("ellipse_arcs") or item.get("curves") or item.get("ellipse_arcs")
    if isinstance(explicit_curves, list):
        arcs = [
            arc for arc in (_ellipse_arc_candidate(curve, item) for curve in explicit_curves if isinstance(curve, dict))
            if arc
        ]
        if arcs:
            if expected_pair and len(arcs) < 2:
                warnings.append(f"{item.get('id')}: paired ellipse arcs requires at least two curve members.")
                return [], warnings
            return arcs[:2] if expected_pair else arcs[:1], warnings

    if kind == "ellipse_arc":
        arc = _ellipse_arc_candidate(item, item)
        if arc:
            return [arc], warnings
        # No direct parameters: fall through to geometry_candidates and the
        # point-fit fallback below instead of failing immediately.

    for candidate in _iter_curve_candidates(item):
        candidate_kind = _candidate_kind(candidate)
        if candidate_kind in {"paired_ellipse_arcs", "paired_ellipse_arc", "bulkhead"}:
            curves = candidate.get("curves") or candidate.get("ellipse_arcs")
            if isinstance(curves, list):
                arcs = [
                    arc for arc in (_ellipse_arc_candidate(curve, item) for curve in curves if isinstance(curve, dict))
                    if arc
                ]
                if len(arcs) >= 2 and _accept_curve_candidate(candidate, item, explicit_geometry=True):
                    return arcs[:2], warnings
        if candidate_kind in {"ellipse_arc", "elliptical_arc"}:
            arc = _ellipse_arc_candidate(candidate, item)
            if arc:
                return [arc], warnings

    if kind == "ellipse_arc" or (kind == "polyline" and _should_attempt_curve_fit(item)):
        points = _points_from_candidate(item)
        fit = _ellipse_fit_from_points(points, _curve_fit_threshold(item)) if points else None
        if fit:
            return [fit], warnings
        if points:
            warnings.append(f"{item.get('id')}: curve hint present but points did not fit an ellipse arc within tolerance.")

    if kind == "ellipse_arc":
        warnings.append(
            f"{item.get('id')}: ellipse_arc could not be resolved; provide center, major_axis, "
            "radius_ratio, start_angle, and end_angle, or geometry_candidates / fit points."
        )
    return [], warnings


def _ellipse_arc_steps(item: Dict[str, Any],
                       arcs: Sequence[Dict[str, Any]],
                       image_height: float,
                       scale: float,
                       step_id: str) -> List[Dict[str, Any]]:
    steps: List[Dict[str, Any]] = []
    for index, arc in enumerate(arcs):
        center = _scale_point(arc["center"], image_height, scale)
        major = arc["major_axis"]
        member_step_id = step_id if len(arcs) == 1 else f"{step_id}_{index + 1}"
        steps.append({
            "step_id": member_step_id,
            "op": "draw_ellipse_arc",
            "args": {
                "center_x": center[0],
                "center_y": center[1],
                "major_x": float(major[0]) * scale,
                "major_y": -float(major[1]) * scale,
                "radius_ratio": float(arc["radius_ratio"]),
                "start_angle": float(arc["start_angle"]),
                "end_angle": float(arc["end_angle"]),
                "layer": _layer_for(item),
            },
            "save_as": f"${member_step_id}",
        })
    return steps


def _item_center(item: Dict[str, Any]) -> Optional[List[float]]:
    geom = _pixel_geometry(item)
    center = _point(geom.get("center") or item.get("center"))
    if center:
        return center
    bbox = item.get("pixel_bbox")
    if isinstance(bbox, (list, tuple)) and len(bbox) >= 4:
        try:
            return [(float(bbox[0]) + float(bbox[2])) / 2.0, (float(bbox[1]) + float(bbox[3])) / 2.0]
        except Exception:
            return None
    points = _points(geom.get("vertices") or geom.get("points") or item.get("points"))
    if points:
        return [sum(point[0] for point in points) / len(points), sum(point[1] for point in points) / len(points)]
    return None


def _cluster_values(values: Sequence[float], tolerance: float = 2.0) -> List[float]:
    if not values:
        return []
    clusters: List[List[float]] = []
    for value in sorted(float(v) for v in values):
        if not clusters or abs(value - clusters[-1][-1]) > tolerance:
            clusters.append([value])
        else:
            clusters[-1].append(value)
    return [sum(cluster) / len(cluster) for cluster in clusters]


def _median_spacing(values: Sequence[float]) -> Optional[float]:
    ordered = sorted(values)
    diffs = [ordered[i + 1] - ordered[i] for i in range(len(ordered) - 1) if ordered[i + 1] - ordered[i] > 1e-6]
    if not diffs:
        return None
    mid = len(diffs) // 2
    return sorted(diffs)[mid]


def _pattern_member_ids(item: Dict[str, Any]) -> List[str]:
    return _refs_from_keys(item, ("member_ids", "members", "instances"))


def _source_member_id(item: Dict[str, Any], member_ids: Sequence[str]) -> Optional[str]:
    explicit = _refs_from_keys(
        item,
        ("source_member_id", "seed_member_id", "prototype_id", "base_member_id", "prototype_member_id"),
    )
    for ref in explicit:
        if not member_ids or ref in member_ids:
            return ref
    return member_ids[0] if member_ids else None


def _pattern_mode(item: Dict[str, Any]) -> str:
    geom = _pixel_geometry(item)
    text = " ".join(
        str(value or "").lower()
        for value in (
            item.get("pattern_type"),
            item.get("array_type"),
            item.get("relationship"),
            item.get("layout"),
            geom.get("pattern_type"),
            geom.get("array_type"),
            geom.get("relationship"),
            geom.get("layout"),
        )
    )
    if any(token in text for token in ("polar", "circular", "radial", "bolt_circle", "bolt circle")):
        return "polar"
    if any(token in text for token in ("rect", "grid", "row", "column", "tube_bundle", "tube bundle")):
        return "rectangular"
    if _number_from_keys(item, ("rows", "row_count", "num_rows", "columns", "cols", "column_count", "num_columns")):
        return "rectangular"
    if _point_from_keys(item, ("center", "array_center", "pattern_center", "polar_center")):
        return "polar"
    return ""


def _relation_ref_maps(spec: Dict[str, Any]) -> Tuple[Dict[str, List[str]], Dict[str, List[str]]]:
    pattern_members: Dict[str, List[str]] = {}
    hatch_boundaries: Dict[str, List[str]] = {}
    relations = spec.get("relations", [])
    if not isinstance(relations, list):
        return pattern_members, hatch_boundaries
    for relation in relations:
        if not isinstance(relation, dict):
            continue
        rtype = str(relation.get("type") or relation.get("relation_type") or relation.get("kind") or "").lower()
        source_refs = _refs_from_value(
            relation.get("source")
            or relation.get("from")
            or relation.get("from_id")
            or relation.get("pattern_id")
            or relation.get("hatch_id")
        )
        target_refs = _refs_from_value(
            relation.get("target")
            or relation.get("to")
            or relation.get("to_id")
            or relation.get("member_id")
            or relation.get("boundary_id")
        )
        if not source_refs or not target_refs:
            continue
        if "boundary" in rtype or rtype in {"bounded_by", "hatch_boundary"}:
            for source in source_refs:
                hatch_boundaries.setdefault(source, [])
                hatch_boundaries[source].extend(target_refs)
        if "pattern" in rtype or "member" in rtype:
            for source in source_refs:
                pattern_members.setdefault(source, [])
                pattern_members[source].extend(target_refs)
    return (
        {key: _unique_strings(value) for key, value in pattern_members.items()},
        {key: _unique_strings(value) for key, value in hatch_boundaries.items()},
    )


def _member_centers(member_ids: Sequence[str], item_by_id: Dict[str, Dict[str, Any]]) -> List[List[float]]:
    centers = []
    for member_id in member_ids:
        item = item_by_id.get(member_id)
        if not item:
            continue
        center = _item_center(item)
        if center:
            centers.append(center)
    return centers


def _rectangular_pattern_args(item: Dict[str, Any],
                              member_ids: Sequence[str],
                              item_by_id: Dict[str, Dict[str, Any]],
                              scale: float) -> Optional[Dict[str, Any]]:
    rows = _number_from_keys(item, ("rows", "row_count", "num_rows"))
    columns = _number_from_keys(item, ("columns", "cols", "column_count", "num_columns"))
    row_spacing_world = _number_from_keys(item, ("row_spacing_world", "drawing_row_spacing"))
    column_spacing_world = _number_from_keys(item, ("column_spacing_world", "drawing_column_spacing"))
    row_spacing_px = _number_from_keys(item, ("row_spacing", "row_pitch", "pitch_y", "spacing_y", "y_spacing"))
    column_spacing_px = _number_from_keys(item, ("column_spacing", "col_spacing", "column_pitch", "pitch_x", "spacing_x", "x_spacing"))
    centers = _member_centers(member_ids, item_by_id)
    if (rows is None or columns is None or row_spacing_px is None or column_spacing_px is None) and len(centers) >= 2:
        xs = _cluster_values([point[0] for point in centers])
        ys = _cluster_values([point[1] for point in centers])
        if columns is None and len(xs) > 1:
            columns = float(len(xs))
        if rows is None and len(ys) > 1:
            rows = float(len(ys))
        if column_spacing_px is None:
            column_spacing_px = _median_spacing(xs)
        if row_spacing_px is None:
            row_spacing_px = _median_spacing(ys)
    if rows is None or columns is None:
        count = _number_from_keys(item, ("count", "member_count", "instance_count"))
        if count and columns is None:
            columns = count
            rows = rows or 1
    if rows is None or columns is None:
        return None
    rows_i = max(1, int(round(rows)))
    columns_i = max(1, int(round(columns)))
    if rows_i <= 1 and columns_i <= 1:
        return None
    if row_spacing_world is None:
        if row_spacing_px is None:
            row_spacing_px = 0.0 if rows_i <= 1 else None
        if row_spacing_px is None:
            return None
        row_spacing_world = -abs(float(row_spacing_px)) * scale
    if column_spacing_world is None:
        if column_spacing_px is None:
            column_spacing_px = 0.0 if columns_i <= 1 else None
        if column_spacing_px is None:
            return None
        column_spacing_world = abs(float(column_spacing_px)) * scale
    return {
        "rows": rows_i,
        "columns": columns_i,
        "row_spacing": row_spacing_world,
        "column_spacing": column_spacing_world,
    }


def _polar_pattern_args(item: Dict[str, Any],
                        member_ids: Sequence[str],
                        item_by_id: Dict[str, Dict[str, Any]],
                        image_height: float,
                        scale: float) -> Optional[Dict[str, Any]]:
    count = _number_from_keys(item, ("count", "member_count", "instance_count"))
    if count is None and member_ids:
        count = float(len(member_ids))
    if count is None or count < 2:
        return None
    center = _point_from_keys(item, ("center", "array_center", "pattern_center", "polar_center"))
    centers = _member_centers(member_ids, item_by_id)
    if center is None and centers:
        center = [sum(point[0] for point in centers) / len(centers), sum(point[1] for point in centers) / len(centers)]
    if center is None:
        return None
    fill_angle = _number_from_keys(item, ("fill_angle", "angle", "angle_deg", "angle_degrees", "sweep_angle")) or 360.0
    world_center = _scale_point(center, image_height, scale)
    return {
        "count": max(2, int(round(count))),
        "fill_angle": float(fill_angle),
        "center_x": world_center[0],
        "center_y": world_center[1],
        "center_z": world_center[2],
    }


def _pattern_plan_info(item: Dict[str, Any],
                       step_id: str,
                       id_to_step: Dict[str, str],
                       item_by_id: Dict[str, Dict[str, Any]],
                       extra_members: Sequence[str],
                       image_height: float,
                       scale: float) -> Tuple[List[Dict[str, Any]], List[str], set]:
    warnings: List[str] = []
    member_ids = _unique_strings([*_pattern_member_ids(item), *extra_members])
    source_id = _source_member_id(item, member_ids)
    if not source_id or source_id not in id_to_step:
        warnings.append(f"{item.get('id')}: pattern could not bind a source member handle.")
        return [], warnings, set()
    mode = _pattern_mode(item)
    if mode == "polar":
        op = "array_polar"
        args = _polar_pattern_args(item, member_ids, item_by_id, image_height, scale)
        expected_count = int(args["count"]) if args else None
    else:
        op = "array_rectangular"
        args = _rectangular_pattern_args(item, member_ids, item_by_id, scale)
        expected_count = int(args["rows"]) * int(args["columns"]) if args else None
    if not args:
        warnings.append(f"{item.get('id')}: pattern has members but no rectangular/polar array relationship that CADPlan can bind.")
        return [], warnings, set()
    source_step = id_to_step[source_id]
    step = {
        "step_id": f"{step_id}_array",
        "op": op,
        "args": {"handle": f"${source_step}", **args},
        "depends_on": [source_step],
        "save_as": f"${step_id}",
    }
    skip_ids = set()
    if expected_count == len(member_ids):
        skip_ids = {member_id for member_id in member_ids if member_id != source_id and member_id in item_by_id}
    elif member_ids:
        warnings.append(
            f"{item.get('id')}: array count does not match member id count; keeping explicit member geometry."
        )
    return [step], warnings, skip_ids


def _hatch_boundary_ids(item: Dict[str, Any], extra_boundaries: Sequence[str]) -> List[str]:
    keys = (
        "boundary_ids",
        "boundary_id",
        "boundary_handles",
        "related_boundary_ids",
        "outer_boundary_ids",
        "boundaries",
        "outer_boundaries",
    )
    return _unique_strings([*_refs_from_keys(item, keys), *extra_boundaries])


def _hatch_plan_steps(item: Dict[str, Any],
                      step_id: str,
                      id_to_step: Dict[str, str],
                      extra_boundaries: Sequence[str],
                      image_height: float,
                      scale: float) -> Tuple[List[Dict[str, Any]], List[str]]:
    warnings: List[str] = []
    steps: List[Dict[str, Any]] = []
    boundary_vars: List[str] = []
    boundary_deps: List[str] = []
    for boundary_id in _hatch_boundary_ids(item, extra_boundaries):
        boundary_step = id_to_step.get(boundary_id)
        if boundary_step:
            boundary_vars.append(f"${boundary_step}")
            boundary_deps.append(boundary_step)
        elif boundary_id.startswith("$"):
            boundary_vars.append(boundary_id)
        else:
            warnings.append(f"{item.get('id')}: hatch boundary id {boundary_id!r} was not compiled.")
    if not boundary_vars and item.get("pixel_bbox"):
        x1, y1, x2, y2 = _scale_bbox(item["pixel_bbox"], image_height, scale)
        boundary_step = f"{step_id}_boundary"
        steps.append({
            "step_id": boundary_step,
            "op": "draw_rectangle",
            "args": {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "layer": DEFAULT_LAYERS["hatch"]},
            "save_as": f"${boundary_step}",
        })
        boundary_vars.append(f"${boundary_step}")
        boundary_deps.append(boundary_step)
    if not boundary_vars:
        warnings.append(f"{item.get('id')}: hatch could not bind a boundary handle.")
        return steps, warnings
    pattern_name = (
        item.get("pattern_name")
        or item.get("hatch_pattern")
        or _pixel_geometry(item).get("pattern_name")
        or _pixel_geometry(item).get("hatch_pattern")
        or item.get("pattern")
        or "ANSI31"
    )
    if not isinstance(pattern_name, str) or not pattern_name.strip():
        pattern_name = "ANSI31"
    add_step_id = step_id
    steps.append({
        "step_id": add_step_id,
        "op": "add_hatch",
        "args": {
            "pattern_name": pattern_name.strip(),
            "associativity": bool(item.get("associativity", True)),
            "layer": DEFAULT_LAYERS["hatch"],
        },
        "save_as": f"${step_id}",
    })
    steps.append({
        "step_id": f"{step_id}_add_boundary",
        "op": "hatch_add_boundary",
        "args": {"handle": f"${step_id}", "boundary_handles": boundary_vars},
        "depends_on": [*boundary_deps, add_step_id],
    })
    return steps, warnings


def _line_step(item: Dict[str, Any],
               image_height: float,
               scale: float,
               step_id: str) -> Optional[Dict[str, Any]]:
    geom = _pixel_geometry(item)
    start = _point(geom.get("start") or item.get("start"))
    end = _point(geom.get("end") or item.get("end"))
    if not start or not end:
        points = _points(geom.get("points") or item.get("points"))
        if len(points) >= 2:
            start, end = points[0], points[1]
    if not start or not end:
        return None
    p1 = _scale_point(start, image_height, scale)
    p2 = _scale_point(end, image_height, scale)
    return {
        "step_id": step_id,
        "op": "draw_line",
        "args": {
            "start_x": p1[0],
            "start_y": p1[1],
            "end_x": p2[0],
            "end_y": p2[1],
            "layer": _layer_for(item),
        },
        "save_as": f"${step_id}",
    }


def _circle_args(item: Dict[str, Any],
                 image_height: float,
                 scale: float) -> Optional[Dict[str, Any]]:
    geom = _pixel_geometry(item)
    center = _point(geom.get("center") or item.get("center"))
    radius = geom.get("radius") or item.get("radius")
    bbox = item.get("pixel_bbox")
    if center is None and bbox:
        center = [(bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0]
    if radius is None and bbox:
        radius = min(abs(bbox[2] - bbox[0]), abs(bbox[3] - bbox[1])) / 2.0
    try:
        radius_f = float(radius) * scale
    except Exception:
        return None
    if not center or radius_f <= 0:
        return None
    c = _scale_point(center, image_height, scale)
    return {"center_x": c[0], "center_y": c[1], "radius": radius_f, "layer": _layer_for(item)}


def _geometry_step(item: Dict[str, Any],
                   image_height: float,
                   scale: float,
                   step_id: str) -> Tuple[List[Dict[str, Any]], List[str]]:
    kind = str(item.get("kind") or "").lower()
    warnings: List[str] = []
    steps: List[Dict[str, Any]] = []
    bbox = item.get("pixel_bbox")
    geom = _pixel_geometry(item)
    curve_kinds = {"ellipse_arc", "paired_ellipse_arcs", "bulkhead"}
    if kind in curve_kinds or (kind == "polyline" and _should_attempt_curve_fit(item)):
        arcs, curve_warnings = _ellipse_arcs_for_item(item)
        warnings.extend(curve_warnings)
        if arcs:
            steps.extend(_ellipse_arc_steps(item, arcs, image_height, scale, step_id))
            return steps, warnings
        if kind in curve_kinds:
            return steps, warnings
    if kind in {"line", "centerline"}:
        step = _line_step(item, image_height, scale, step_id)
        if step:
            steps.append(step)
        else:
            warnings.append(f"{item.get('id')}: line geometry missing endpoints.")
    elif kind in {"circle", "hole"}:
        args = _circle_args(item, image_height, scale)
        if args:
            steps.append({"step_id": step_id, "op": "draw_circle", "args": args, "save_as": f"${step_id}"})
        else:
            warnings.append(f"{item.get('id')}: circle/hole geometry missing center or radius.")
    elif kind == "arc":
        center = _point(geom.get("center") or item.get("center"))
        radius = geom.get("radius") or item.get("radius")
        try:
            radius_f = float(radius) * scale
            start_angle = float(geom.get("start_angle", item.get("start_angle")))
            end_angle = float(geom.get("end_angle", item.get("end_angle")))
        except Exception:
            warnings.append(f"{item.get('id')}: arc requires center, radius, start_angle, and end_angle.")
            return steps, warnings
        if not center:
            warnings.append(f"{item.get('id')}: arc center is missing.")
            return steps, warnings
        c = _scale_point(center, image_height, scale)
        steps.append({
            "step_id": step_id,
            "op": "draw_arc",
            "args": {
                "center_x": c[0],
                "center_y": c[1],
                "radius": radius_f,
                "start_angle": start_angle,
                "end_angle": end_angle,
                "layer": _layer_for(item),
            },
            "save_as": f"${step_id}",
        })
    elif kind == "ellipse":
        center = _point(geom.get("center") or item.get("center"))
        major = _point(geom.get("major_axis") or item.get("major_axis"))
        ratio = geom.get("radius_ratio") or item.get("radius_ratio")
        if not center or not major or ratio is None:
            warnings.append(f"{item.get('id')}: ellipse requires center, major_axis, and radius_ratio.")
            return steps, warnings
        c = _scale_point(center, image_height, scale)
        steps.append({
            "step_id": step_id,
            "op": "draw_ellipse",
            "args": {
                "center_x": c[0],
                "center_y": c[1],
                "major_x": float(major[0]) * scale,
                "major_y": -float(major[1]) * scale,
                "radius_ratio": float(ratio),
                "layer": _layer_for(item),
            },
            "save_as": f"${step_id}",
        })
    elif kind in {"polyline", "chamfered_rectangle", "filleted_rectangle", "slot"}:
        points = _points(geom.get("vertices") or geom.get("points") or item.get("vertices") or item.get("points"))
        if not points and bbox and kind in {"chamfered_rectangle", "filleted_rectangle"}:
            warnings.append(f"{item.get('id')}: {kind} has no explicit vertices/segments; refusing to simplify to rectangle.")
            return steps, warnings
        if not points:
            warnings.append(f"{item.get('id')}: polyline-like geometry missing points.")
            return steps, warnings
        flat: List[float] = []
        for point in points:
            p = _scale_point(point, image_height, scale)
            flat.extend([p[0], p[1]])
        steps.append({
            "step_id": step_id,
            "op": "draw_polyline",
            "args": {"points": flat, "closed": bool(geom.get("closed", True)), "layer": _layer_for(item)},
            "save_as": f"${step_id}",
        })
        if kind == "filleted_rectangle" and (item.get("radius") or geom.get("radius")):
            steps.append({
                "step_id": f"{step_id}_fillet",
                "op": "fillet_polyline",
                "args": {"handle": f"${step_id}", "radius": float(item.get("radius") or geom.get("radius")) * scale},
                "depends_on": [step_id],
            })
        if kind == "chamfered_rectangle" and (item.get("chamfer_distance") or geom.get("chamfer_distance")):
            dist = float(item.get("chamfer_distance") or geom.get("chamfer_distance")) * scale
            steps.append({
                "step_id": f"{step_id}_chamfer",
                "op": "chamfer_polyline",
                "args": {"handle": f"${step_id}", "distance1": dist, "distance2": dist},
                "depends_on": [step_id],
            })
    elif kind == "rectangle":
        if not bbox:
            warnings.append(f"{item.get('id')}: rectangle requires pixel_bbox.")
            return steps, warnings
        x1, y1, x2, y2 = _scale_bbox(bbox, image_height, scale)
        steps.append({
            "step_id": step_id,
            "op": "draw_rectangle",
            "args": {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "layer": _layer_for(item)},
            "save_as": f"${step_id}",
        })
    elif kind == "dimension":
        p1 = _point(geom.get("p1") or geom.get("start") or item.get("p1"))
        p2 = _point(geom.get("p2") or geom.get("end") or item.get("p2"))
        text_point = _point(geom.get("text_point") or item.get("text_point"))
        if not p1 or not p2:
            warnings.append(f"{item.get('id')}: dimension missing measurement points; not drawing fake text.")
            return steps, warnings
        if not text_point and bbox:
            text_point = [(bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0]
        if not text_point:
            warnings.append(f"{item.get('id')}: dimension missing text point; not drawing fake text.")
            return steps, warnings
        wp1 = _scale_point(p1, image_height, scale)
        wp2 = _scale_point(p2, image_height, scale)
        wt = _scale_point(text_point, image_height, scale)
        steps.append({
            "step_id": step_id,
            "op": "add_linear_dimension",
            "args": {
                "x1": wp1[0],
                "y1": wp1[1],
                "x2": wp2[0],
                "y2": wp2[1],
                "text_x": wt[0],
                "text_y": wt[1],
                "layer": _layer_for(item),
            },
            "save_as": f"${step_id}",
        })
    elif kind == "text":
        point = _point(geom.get("insert") or geom.get("point") or item.get("point"))
        if not point and bbox:
            point = [bbox[0], bbox[3]]
        text = str(item.get("text") or geom.get("text") or item.get("label") or "").strip()
        if not point or not text:
            warnings.append(f"{item.get('id')}: text requires insertion point and text.")
            return steps, warnings
        p = _scale_point(point, image_height, scale)
        steps.append({
            "step_id": step_id,
            "op": "draw_text",
            "args": {"text": text, "insert_x": p[0], "insert_y": p[1], "height": float(item.get("height") or 2.5), "layer": _layer_for(item)},
            "save_as": f"${step_id}",
        })
    elif kind == "leader":
        points = _points(geom.get("points") or item.get("points"))
        text = str(item.get("text") or geom.get("text") or "").strip()
        if len(points) < 2 or not text:
            warnings.append(f"{item.get('id')}: leader requires at least two points and text.")
            return steps, warnings
        world_points = [_scale_point(point, image_height, scale) for point in points]
        steps.append({
            "step_id": step_id,
            "op": "add_mleader",
            "args": {"text": text, "points": world_points, "layer": _layer_for(item)},
            "save_as": f"${step_id}",
        })
    elif kind == "table":
        if not bbox:
            warnings.append(f"{item.get('id')}: table requires pixel_bbox.")
            return steps, warnings
        rows = item.get("rows") or geom.get("rows") or []
        row_count = len(rows) if isinstance(rows, list) and rows else int(item.get("row_count") or 1)
        col_count = max((len(row) for row in rows if isinstance(row, list)), default=int(item.get("column_count") or 1))
        x1, y1, x2, y2 = _scale_bbox(bbox, image_height, scale)
        row_height = abs(y2 - y1) / max(row_count, 1)
        col_width = abs(x2 - x1) / max(col_count, 1)
        steps.append({
            "step_id": step_id,
            "op": "add_table",
            "args": {
                "insert_x": min(x1, x2),
                "insert_y": max(y1, y2),
                "rows": row_count,
                "columns": col_count,
                "row_height": row_height,
                "column_width": col_width,
                "layer": _layer_for(item),
            },
            "save_as": f"${step_id}",
        })
        if isinstance(rows, list):
            for r_index, row in enumerate(rows):
                if not isinstance(row, list):
                    continue
                for c_index, cell in enumerate(row):
                    steps.append({
                        "step_id": f"{step_id}_cell_{r_index}_{c_index}",
                        "op": "edit_table_cell",
                        "args": {"table_handle": f"${step_id}", "row": r_index, "col": c_index, "text": str(cell)},
                        "depends_on": [step_id],
                    })
    elif kind in {"hatch", "pattern"}:
        warnings.append(f"{item.get('id')}: {kind} is preserved in spec but requires boundary/member handles after geometry creation.")
    else:
        warnings.append(f"{item.get('id')}: unsupported kind {kind}.")
    return steps, warnings


def compile_image_spec_to_cad_plan(image_id: Optional[str] = None,
                                   spec: Optional[Dict[str, Any]] = None,
                                   units: str = "mm",
                                   scale_mode: str = "dimension_first",
                                   database: Optional[CADDatabase] = None) -> ToolResult:
    """Compile an ImageDrawingSpec into a guarded CADPlan without modifying DWG."""
    db = get_db(database)
    trace, spec_data, calibration, context_warnings = _trace_context(db, image_id, spec, units, scale_mode)
    if not spec_data:
        return error_result(
            "No ImageDrawingSpec is available.",
            data={"image_id": image_id},
            warnings=context_warnings,
            next_tools=["prepare_image_trace", "submit_image_drawing_spec"],
        )
    image_height = float((trace or {}).get("image_height") or spec_data.get("image_height") or 1000)
    scale = float(calibration.get("scale") or 1.0)
    warnings: List[str] = list(context_warnings)
    steps: List[Dict[str, Any]] = []
    for layer in sorted(set(DEFAULT_LAYERS.values())):
        steps.append({
            "step_id": f"layer_{layer.lower().replace('-', '_')}",
            "op": "create_layer",
            "args": {"name": layer},
            "writes": True,
        })
    items: List[Tuple[str, Dict[str, Any]]] = []
    id_to_step: Dict[str, str] = {}
    item_by_id: Dict[str, Dict[str, Any]] = {}
    for section in ("geometry", "features", "annotations", "tables"):
        for item in _raw_items_for_section(spec_data, section):
            items.append((section, item))
    seen_ids = set()
    item_records: List[Tuple[str, str, Dict[str, Any]]] = []
    for index, (_section, item) in enumerate(items, start=1):
        raw_id = str(item.get("id") or f"item_{index}")
        safe_id = _safe_step_id(raw_id, f"item_{index}")
        if safe_id in seen_ids:
            safe_id = f"{safe_id}_{index}"
        seen_ids.add(safe_id)
        id_to_step[raw_id] = safe_id
        item_by_id[raw_id] = item
        item_records.append((raw_id, safe_id, item))

    relation_pattern_members, relation_hatch_boundaries = _relation_ref_maps(spec_data)
    pattern_steps: Dict[str, List[Dict[str, Any]]] = {}
    skip_item_ids = set()
    relation_warnings: List[str] = []
    for raw_id, safe_id, item in item_records:
        if str(item.get("kind") or "").lower() != "pattern":
            continue
        item_steps, item_warnings, pattern_skip_ids = _pattern_plan_info(
            item,
            safe_id,
            id_to_step,
            item_by_id,
            relation_pattern_members.get(raw_id, []),
            image_height,
            scale,
        )
        if item_steps:
            pattern_steps[raw_id] = item_steps
            skip_item_ids.update(pattern_skip_ids)
        relation_warnings.extend(item_warnings)

    hatch_steps: Dict[str, List[Dict[str, Any]]] = {}
    for raw_id, safe_id, item in item_records:
        if str(item.get("kind") or "").lower() != "hatch":
            continue
        item_steps, item_warnings = _hatch_plan_steps(
            item,
            safe_id,
            id_to_step,
            relation_hatch_boundaries.get(raw_id, []),
            image_height,
            scale,
        )
        if item_steps:
            hatch_steps[raw_id] = item_steps
        relation_warnings.extend(item_warnings)

    for raw_id, safe_id, item in item_records:
        kind = str(item.get("kind") or "").lower()
        if raw_id in skip_item_ids or kind in {"pattern", "hatch"}:
            continue
        item_steps, item_warnings = _geometry_step(item, image_height, scale, safe_id)
        steps.extend(item_steps)
        warnings.extend(item_warnings)
    for raw_id, _safe_id, item in item_records:
        kind = str(item.get("kind") or "").lower()
        if kind == "pattern":
            if raw_id in pattern_steps:
                steps.extend(pattern_steps[raw_id])
            elif _pattern_member_ids(item) or relation_pattern_members.get(raw_id):
                warnings.append(f"{item.get('id')}: pattern is preserved in spec but could not bind a CAD array handle.")
        elif kind == "hatch":
            if raw_id in hatch_steps:
                steps.extend(hatch_steps[raw_id])
            else:
                warnings.append(f"{item.get('id')}: hatch is preserved in spec but could not bind a CAD hatch boundary handle.")
    warnings.extend(relation_warnings)
    plan = {
        "plan_id": stable_id("plan", image_id or "", json.dumps(spec_data, sort_keys=True, default=str))[:24],
        "description": "Trace mechanical engineering drawing from ImageDrawingSpec/v1.",
        "units": units or calibration.get("units") or "mm",
        "risk_level": "medium",
        "requires_confirmation": True,
        "variables": {},
        "steps": steps,
        "constraints": [
            {
                "type": "image_trace_fidelity",
                "source": image_id or "inline_spec",
                "policy": "Do not silently downgrade chamfers, fillets, ellipse arcs, paired curves, holes, slots, patterns, dimensions, hatches, or tables.",
            }
        ],
        "metadata": {
            "source": "image_trace",
            "image_id": image_id or (trace or {}).get("image_id"),
            "calibration": calibration,
            "feature_count": len(_raw_items_for_section(spec_data, "features")),
            "geometry_count": len(_raw_items_for_section(spec_data, "geometry")),
            "annotation_count": len(_raw_items_for_section(spec_data, "annotations")),
            "table_count": len(_raw_items_for_section(spec_data, "tables")),
            "component_hypothesis_count": len(_raw_items_for_section(spec_data, "component_hypotheses")),
        },
    }
    fidelity = validate_image_fidelity_contract(spec_data, plan, database=db)
    warnings.extend(fidelity.get("warnings", []))
    if not fidelity.get("ok"):
        return error_result(
            "Compiled CADPlan failed the image trace fidelity contract.",
            data={"plan": plan, "fidelity": fidelity.get("data", {}), "calibration": calibration},
            warnings=sorted(set(warnings)),
            next_tools=["validate_image_drawing_spec", "compile_image_spec_to_cad_plan"],
        )
    return ok_result(
        "Compiled ImageDrawingSpec to CADPlan.",
        data={"plan": plan, "fidelity": fidelity.get("data", {}), "calibration": calibration},
        warnings=sorted(set(warnings)),
        next_tools=["validate_image_fidelity_contract", "validate_cad_plan", "dry_run_cad_plan"],
    )


def _plan_ops_for_var(plan: Dict[str, Any], item_id: str) -> List[str]:
    safe = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in str(item_id).lower()).strip("_")
    ops = []
    for step in plan.get("steps", []) if isinstance(plan.get("steps"), list) else []:
        step_id = str(step.get("step_id") or "")
        if step_id == safe or step_id.startswith(f"{safe}_"):
            ops.append(str(step.get("op") or ""))
    return ops


def _requires_curve_primitive(item: Dict[str, Any]) -> bool:
    kind = str(item.get("kind") or "").lower()
    if kind in {"ellipse_arc", "paired_ellipse_arcs", "bulkhead"}:
        return True
    if kind != "polyline":
        return False
    hint = _curve_hint_text(item)
    strong_tokens = (
        "ellipse_arc",
        "paired_ellipse",
        "elliptic",
        "bulkhead",
        "舱壁",
        "椭圆",
    )
    if any(token in hint for token in strong_tokens):
        return True
    for candidate in _iter_curve_candidates(item):
        if _candidate_kind(candidate) in {"ellipse_arc", "elliptical_arc", "paired_ellipse_arcs", "bulkhead"}:
            return True
    return False


def validate_image_fidelity_contract(spec: Dict[str, Any],
                                     cad_plan: Dict[str, Any],
                                     database: Optional[CADDatabase] = None) -> ToolResult:
    """Reject silent simplification of feature-critical image trace elements."""
    del database
    if not isinstance(spec, dict):
        return error_result("spec must be a JSON object.")
    if not isinstance(cad_plan, dict):
        return error_result("cad_plan must be a JSON object.")
    errors: List[Dict[str, Any]] = []
    warnings: List[str] = []
    relation_pattern_members, _relation_hatch_boundaries = _relation_ref_maps(spec)
    compiled_pattern_members = set()
    for section in ("features", "geometry"):
        for item in _raw_items_for_section(spec, section):
            item_id = str(item.get("id") or "")
            if str(item.get("kind") or "").lower() != "pattern":
                continue
            ops = _plan_ops_for_var(cad_plan, item_id)
            if any(op in {"array_rectangular", "array_polar", "insert_minsert_block"} for op in ops):
                compiled_pattern_members.update(_pattern_member_ids(item))
                compiled_pattern_members.update(relation_pattern_members.get(item_id, []))
    for section in ("features", "geometry"):
        for item in _raw_items_for_section(spec, section):
            item_id = str(item.get("id") or "")
            kind = str(item.get("kind") or "").lower()
            ops = _plan_ops_for_var(cad_plan, item_id)
            if kind == "ellipse_arc" and "draw_ellipse_arc" not in ops:
                errors.append({
                    "id": item_id,
                    "kind": kind,
                    "message": "ellipse_arc must compile to draw_ellipse_arc, not a polyline approximation.",
                    "ops": ops,
                })
            if kind in {"paired_ellipse_arcs", "bulkhead"}:
                if ops.count("draw_ellipse_arc") < 2:
                    errors.append({
                        "id": item_id,
                        "kind": kind,
                        "message": f"{kind} must preserve both ellipse arc members.",
                        "ops": ops,
                    })
            if kind == "polyline" and _requires_curve_primitive(item) and "draw_ellipse_arc" not in ops:
                errors.append({
                    "id": item_id,
                    "kind": kind,
                    "message": "polyline carries an ellipse-arc/bulkhead hint and cannot remain a plain polyline.",
                    "ops": ops,
                })
            if kind == "chamfered_rectangle":
                if ops == ["draw_rectangle"] or "draw_rectangle" in ops and not {"draw_polyline", "chamfer_polyline"}.intersection(ops):
                    errors.append({
                        "id": item_id,
                        "kind": kind,
                        "message": "chamfered_rectangle cannot be compiled as a plain rectangle.",
                        "ops": ops,
                    })
                if not ops:
                    errors.append({"id": item_id, "kind": kind, "message": "chamfered_rectangle was not compiled.", "ops": ops})
            if kind == "filleted_rectangle":
                if not {"fillet_polyline", "draw_arc"}.intersection(ops):
                    errors.append({
                        "id": item_id,
                        "kind": kind,
                        "message": "filleted_rectangle must preserve radii or arc segments.",
                        "ops": ops,
                    })
                if not ops:
                    errors.append({"id": item_id, "kind": kind, "message": "filleted_rectangle was not compiled.", "ops": ops})
            if kind == "hole" and not ops and item_id not in compiled_pattern_members:
                errors.append({"id": item_id, "kind": kind, "message": "hole feature was not compiled.", "ops": ops})
            if kind == "slot" and not ops and item_id not in compiled_pattern_members:
                errors.append({"id": item_id, "kind": kind, "message": "slot feature was not compiled.", "ops": ops})
            if kind == "pattern":
                members = item.get("members") or item.get("member_ids") or item.get("instances")
                if not members:
                    errors.append({
                        "id": item_id,
                        "kind": kind,
                        "message": "pattern lacks members; repeated features may be flattened.",
                        "ops": ops,
                    })
                if not any(op in {"array_rectangular", "array_polar", "insert_minsert_block"} for op in ops):
                    warnings.append(f"Pattern {item_id} has no CAD array op yet; member relationship remains in the spec.")
            if kind == "hatch":
                if not ops:
                    warnings.append(f"Hatch {item_id} has no CAD hatch op yet; boundary relationship remains in the spec.")
                elif "hatch_add_boundary" not in ops:
                    warnings.append(f"Hatch {item_id} has no hatch_add_boundary op yet; boundary relationship remains in the spec.")
    for item in _raw_items_for_section(spec, "annotations"):
        item_id = str(item.get("id") or "")
        kind = str(item.get("kind") or "").lower()
        ops = _plan_ops_for_var(cad_plan, item_id)
        if kind == "dimension" and "draw_text" in ops:
            errors.append({
                "id": item_id,
                "kind": kind,
                "message": "dimension must use real dimension tools, not text.",
                "ops": ops,
            })
    if errors:
        return error_result(
            f"Image trace fidelity contract failed for {len(errors)} item(s).",
            data={"errors": errors, "valid": False},
            warnings=warnings,
            next_tools=["compile_image_spec_to_cad_plan", "validate_image_drawing_spec"],
        )
    return ok_result(
        "Image trace fidelity contract passed.",
        data={"valid": True, "checked_feature_count": len(_raw_items_for_section(spec, "features"))},
        warnings=warnings,
        next_tools=["validate_cad_plan", "dry_run_cad_plan"],
    )


__all__ = [
    "prepare_image_trace",
    "validate_image_drawing_spec",
    "submit_image_drawing_spec",
    "prepare_visual_semantic_context",
    "validate_image_fidelity_contract",
    "compile_image_spec_to_cad_plan",
]
