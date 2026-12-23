"""CAD MCP Tools — Dimensioning: linear, aligned, angular, radial, diametric, ordinate."""
import math
from dataclasses import dataclass, field
from typing import Any, Optional, List, Tuple, Dict
from src.operation_result import controller_message as _controller_message
from src.cad_controller import get_controller, to_variant_point
from src.cad_database import get_database
from src.cad_understanding.dimension_features import projected_span
from src.cad_understanding.plan_contract import valid_dimension_text, valid_feature_refs
from src.document_scope import document_scope, record_document_write, same_document
from src.cad_utils import prepare_drawing_layer as _prepare_drawing_layer
from src.cad_utils import (
    created_handle,
    format_error,
    format_success,
    lisp_handent as _lisp_handent,
    lisp_point as _lisp_point,
)

ctrl = get_controller()
db = get_database()


@dataclass
class _AlignedDimensions:
    """Recent line locations for AutoCAD versions exposing only displaced text points."""

    document: Any
    latest: str = ""
    anchors: dict = field(default_factory=dict)
    features: dict = field(default_factory=dict)

    def remember(self, handle, first, second, line, text, refs=None):
        self.latest = handle.upper()
        self.anchors[self.latest] = (first, second, line, text)
        self.features.pop(self.latest, None)
        if refs:
            self.features[self.latest] = [dict(ref) for ref in refs]
        if len(self.anchors) > 256:
            oldest = next(iter(self.anchors))
            self.anchors.pop(oldest)
            self.features.pop(oldest, None)

    def line_point(self, handle, info):
        anchor = self.anchors.get(handle.upper())
        if not anchor:
            return None
        first, second, line, text = anchor
        if not _matches_point(info.get("extension_line_1_point"), first):
            return None
        if not _matches_point(info.get("extension_line_2_point"), second):
            return None
        if info.get("text_movement") not in (1, 2) and text and not _matches_point(info.get("text_position"), text):
            return None
        return line


def _controller_error(result: Any, action: str) -> Optional[str]:
    if isinstance(result, dict) and not result.get("success", True):
        message = result.get("message") or result.get("error") or str(result)
        return format_error(f"{action} failed: {message}")
    return None


def _extract_handle_or_error(result: Any, action: str) -> Tuple[Optional[str], Optional[str]]:
    error = _controller_error(result, action)
    if error:
        return None, error
    if isinstance(result, dict):
        handle = result.get("handle") or result.get("new_handle")
    else:
        handle = getattr(result, "Handle", None)
    if not handle:
        return None, format_error(f"{action} failed: no entity handle was returned.")
    return str(handle), None


def _dimension_geometry_error(readback, kind, origins, center, measurement):
    """Check geometry only where this dimension's native interface exposes it."""
    actual_kind = readback.get("entity_type")
    if kind and actual_kind and actual_kind != kind:
        return f"expected {kind}, got {actual_kind}"
    if center is not None and readback.get("center") is not None and not _matches_point(readback["center"], center):
        return "center differs from the requested center"
    if center is not None and "angle_vertex" in readback and not _matches_point(readback["angle_vertex"], center):
        return "angle vertex differs from the requested vertex"
    if not origins:
        return None
    observed = [readback.get(f"extension_line_{index}_point") for index in (1, 2)]
    # Some native dimensions normalize the order of the extension lines.
    if not any(
        all(actual is None or _matches_point(actual, point) for actual, point in zip(observed, pair))
        for pair in (origins, origins[::-1])
    ):
        return "extension line origins differ from the requested points"
    if center is None:
        return None

    # ArcPoint and TextPosition can move with the style. The two rays determine
    # the compatible sectors without guessing which side AutoCAD selected.
    first, second = origins
    radii = math.dist(center, first), math.dist(center, second)
    if not min(radii):
        return None
    directions = [math.atan2(y - center[1], x - center[0]) for x, y, _ in origins]
    angle = abs(math.remainder(directions[1] - directions[0], math.tau))
    candidates = (angle, math.tau - angle)
    if kind == "AcDb2LineAngularDimension":
        candidates += (math.pi - angle, math.pi + angle)
    if kind == "AcDbArcDimension":
        scale = readback.get("linear_scale_factor")
        if scale is None or not math.isclose(*radii, rel_tol=1e-9, abs_tol=1e-6):
            return None  # A missing entity scale cannot be inferred from the active style.
        candidates = tuple(sweep * radii[0] * scale for sweep in candidates)
    if not any(math.isclose(measurement, value, rel_tol=1e-9, abs_tol=1e-6) for value in candidates):
        return f"native Measurement {measurement:g} is incompatible with the requested geometry"
    return None


def _read_feature_span(origins, refs):
    if not valid_feature_refs(refs):
        raise ValueError("Expected two handle/snap pairs for the dimension origins.")
    handles = list(dict.fromkeys(ref["handle"].upper() for ref in refs))
    result = ctrl.scan_model_space(max_entities=len(handles), handles=handles,
                                   detail_level="standard", include_bounding_boxes=False)
    if result.get("success") is False:
        raise ValueError(result.get("message", "Could not read dimension features."))
    entities = {e["handle"].upper(): e for e in result["entities"] if "error" not in e}
    return projected_span(origins, refs, entities)


def _dimension_readback(handle: str, action: str, message: str,
                        drawing_measurement: Optional[float] = None,
                        apply_linear_scale: bool = True, *, kind=None, origins=None, center=None, feature_refs=None) -> str:
    """Verify a newly created dimension against native AutoCAD properties."""
    readback = ctrl.get_dimension_properties(handle)
    if not readback.get("success", False):
        return format_error(f"{action} readback failed: {readback.get('message', readback)}")
    scale = readback.get("linear_scale_factor")
    measurement = readback.get("measurement")
    expected = None
    if drawing_measurement is not None:
        if apply_linear_scale and scale is None:
            return format_error(f"{action} readback failed: native LinearScaleFactor is unavailable for {handle}.")
        expected = drawing_measurement * float(scale) if apply_linear_scale else drawing_measurement
    try:
        numeric_measurement = float(measurement)
        if not math.isfinite(numeric_measurement):
            raise ValueError("non-finite measurement")
    except (TypeError, ValueError, OverflowError):
        return format_error(f"{action} readback mismatch: native Measurement is unknown")
    mismatch = _dimension_geometry_error(readback, kind, origins, center, numeric_measurement)
    if mismatch:
        return format_error(f"{action} readback mismatch: {mismatch}. Inspect {handle} before retrying.")
    extra = {}
    if feature_refs:
        try:
            observed = [readback.get(f"extension_line_{i}_point") for i in (1, 2)]
            if readback.get("entity_type") != kind or any(not _matches_point(p, q) for p, q in zip(observed, origins)):
                raise ValueError("The two ordered extension line origins could not be verified.")
            extra["feature_span"] = _read_feature_span(observed, feature_refs)
            if abs(extra["feature_span"]["drawing_actual"] * scale - numeric_measurement) > 1e-3:
                raise ValueError("Scaled feature span does not match Measurement.")
        except Exception as exc:
            return format_error(f"{action} feature readback failed: {exc} Inspect {handle} before retrying.")
    if expected is not None and not math.isclose(
        numeric_measurement, expected, rel_tol=0.0,
        abs_tol=max(1e-6, abs(expected) * 1e-9),
    ):
        return format_error(
            f"{action} readback mismatch: drawing={drawing_measurement:g}, "
            f"DIMLFAC={scale}, expected={expected:g}, actual={measurement}"
        )
    return format_success(
        f"{message} ({numeric_measurement:g} native units)",
        handle=handle,
        measurement=numeric_measurement,
        text_override=readback.get("text_override"),
        text_position=readback.get("text_position"),
        text_movement=readback.get("text_movement"),
        style_name=readback.get("style_name"),
        linear_scale_factor=scale,
        **extra,
    )


@document_scope()
def add_linear_dimension(x1: float, y1: float, x2: float, y2: float,
                         text_x: float, text_y: float,
                         z1: float = 0.0, z2: float = 0.0, text_z: float = 0.0,
                         layer: Optional[str] = None, feature_refs: Optional[List[Dict[str, str]]] = None) -> str:
    """添加对齐线性标注（测量两点间距离）。

    Args:
        x1, y1: 第一个测量点坐标
        x2, y2: 第二个测量点坐标
        text_x, text_y: 标注文字位置
        z1, z2, text_z: Z坐标
        layer: 图层名称
    """
    origins = ((x1, y1, z1), (x2, y2, z2))
    if feature_refs is not None:
        try:
            _read_feature_span(origins, feature_refs)
        except Exception as exc:
            return format_error(f"Invalid dimension features: {exc}")
    if error := _prepare_drawing_layer(ctrl, layer):
        return error
    dim = ctrl.add_dimension_linear(*origins, (text_x, text_y, text_z))
    handle, error = _extract_handle_or_error(dim, "Add linear dimension")
    if error:
        return error
    result = _dimension_readback(
        handle, "Linear dimension", "Added linear dimension", math.dist(*origins),
        kind="AcDbAlignedDimension", origins=origins, feature_refs=feature_refs,
    )
    if result.ok:
        recent = getattr(ctrl, "_aligned_dimensions", None)
        if not isinstance(recent, _AlignedDimensions) or not same_document(recent.document, ctrl.doc):
            recent = ctrl._aligned_dimensions = _AlignedDimensions(ctrl.doc)
        recent.remember(handle, *origins, (text_x, text_y, text_z),
                        result.fields.get("text_position"), feature_refs)
    return result


def add_rotated_dimension(x1: float, y1: float, x2: float, y2: float,
                          text_x: float, text_y: float, rotation: float,
                          layer: Optional[str] = None) -> str:
    """添加旋转线性标注。

    Args:
        x1, y1:   第一个测量点
        x2, y2:   第二个测量点
        text_x, text_y: 标注文字位置
        rotation: 标注旋转角度（度）
        layer:    图层名称
    """
    if error := _prepare_drawing_layer(ctrl, layer):
        return error
    origins = ((x1, y1, 0), (x2, y2, 0))
    dim = ctrl.add_dimension_rotated(*origins, (text_x, text_y, 0), rotation)
    handle, error = _extract_handle_or_error(dim, "Add rotated dimension")
    if error:
        return error
    rotation_rad = math.radians(rotation)
    projected_distance = abs(
        (x2 - x1) * math.cos(rotation_rad) + (y2 - y1) * math.sin(rotation_rad)
    )
    return _dimension_readback(
        handle, "Rotated dimension", "Added rotated dimension", projected_distance,
        kind="AcDbRotatedDimension", origins=origins,
    )


def add_angular_dimension(center_x: float, center_y: float,
                          x1: float, y1: float, x2: float, y2: float,
                          text_x: float, text_y: float,
                          layer: Optional[str] = None) -> str:
    """添加角度标注。

    Args:
        center_x, center_y: 角度顶点坐标
        x1, y1:  第一条边上的点
        x2, y2:  第二条边上的点
        text_x, text_y: 标注文字位置
        layer:   图层名称
    """
    if error := _prepare_drawing_layer(ctrl, layer):
        return error
    center, origins = (center_x, center_y, 0), ((x1, y1, 0), (x2, y2, 0))
    dim = ctrl.add_dimension_angular(center, *origins, (text_x, text_y, 0))
    handle, error = _extract_handle_or_error(dim, "Add angular dimension")
    if error:
        return error
    return _dimension_readback(
        handle, "Angular dimension", "Added angular dimension",
        kind="AcDb2LineAngularDimension", origins=origins, center=center,
    )


def add_radial_dimension(center_x: float, center_y: float,
                         chord_x: float, chord_y: float,
                         leader_length: float = 0.0,
                         layer: Optional[str] = None) -> str:
    """添加半径标注（用于圆弧或圆）。

    Args:
        center_x, center_y: 圆心坐标
        chord_x, chord_y:   标注点坐标（圆弧上的点）
        leader_length:      引线长度（0=自动）
        layer:              图层名称
    """
    if error := _prepare_drawing_layer(ctrl, layer):
        return error
    dim = ctrl.add_dimension_radial(
        (center_x, center_y, 0), (chord_x, chord_y, 0), leader_length)
    handle, error = _extract_handle_or_error(dim, "Add radial dimension")
    if error:
        return error
    r = math.hypot(chord_x - center_x, chord_y - center_y)
    return _dimension_readback(
        handle, "Radial dimension", f"Added radial dimension (R{r:.2f} drawing units)", r,
        kind="AcDbRadialDimension", center=(center_x, center_y, 0),
    )


def add_diametric_dimension(chord1_x: float, chord1_y: float,
                            chord2_x: float, chord2_y: float,
                            leader_length: float = 0.0,
                            layer: Optional[str] = None) -> str:
    """添加直径标注（用于圆）。

    Args:
        chord1_x, chord1_y: 第一个直径端点
        chord2_x, chord2_y: 第二个直径端点（对点）
        leader_length:      引线长度
        layer:              图层名称
    """
    if error := _prepare_drawing_layer(ctrl, layer):
        return error
    dim = ctrl.add_dimension_diametric(
        (chord1_x, chord1_y, 0), (chord2_x, chord2_y, 0), leader_length)
    handle, error = _extract_handle_or_error(dim, "Add diametric dimension")
    if error:
        return error
    d = math.hypot(chord2_x - chord1_x, chord2_y - chord1_y)
    return _dimension_readback(
        handle, "Diametric dimension", f"Added diametric dimension (D{d:.2f} drawing units)", d,
        kind="AcDbDiametricDimension",
    )


def add_ordinate_dimension(x: float, y: float,
                           leader_end_x: float, leader_end_y: float,
                           use_x_axis: bool = True,
                           layer: Optional[str] = None) -> str:
    """添加坐标标注（显示X或Y坐标值）。

    Args:
        x, y:           要标注的点坐标
        leader_end_x, leader_end_y: 引线终点
        use_x_axis:     True=标注X坐标, False=标注Y坐标
        layer:          图层名称
    """
    if error := _prepare_drawing_layer(ctrl, layer):
        return error
    dim = ctrl.add_dimension_ordinate(
        (x, y, 0), (leader_end_x, leader_end_y, 0), use_x_axis)
    handle, error = _extract_handle_or_error(dim, "Add ordinate dimension")
    if error:
        return error
    axis = "X" if use_x_axis else "Y"
    return _dimension_readback(handle, "Ordinate dimension", f"Added {axis} ordinate dimension",
                               kind="AcDbOrdinateDimension")


def get_dimension_styles() -> str:
    """List all dimension styles."""
    styles = ctrl.get_dim_styles()
    error = _controller_error(styles, "Get dimension styles")
    if error:
        return error
    if not styles:
        return "No dimension styles."
    lines = [f"Dimension styles ({len(styles)}):"]
    for i, s in enumerate(styles):
        if isinstance(s, dict):
            name = s.get("name", "<unnamed>")
        else:
            name = str(s)
        line = f"  [{i}] {name}"
        if isinstance(s, dict):
            factor = s.get("linear_scale_factor")
            line += f" DIMLFAC={factor if factor is not None else 'null'}"
            if s.get("active"):
                current = s["document_values_including_overrides"]
                line += f" (active, document values including overrides: {current})"
        lines.append(line)
    lines.append("null means the saved value is unavailable on IAcadDimStyle.")
    return "\n".join(lines)


def copy_dimension_style(source_name: Optional[str] = None, new_name: str = "",
                         linear_scale_factor: Optional[float] = None, *, source: str = "style") -> str:
    """复制具名样式或当前文档的标注覆盖值。"""
    r = ctrl.copy_dim_style(source_name, new_name, linear_scale_factor=linear_scale_factor, source=source)
    return _controller_message(r)


def set_current_dimension_style(name: str,
                                linear_scale_factor: Optional[float] = None) -> str:
    """设置当前标注样式。

    Args:
        name: 标注样式名称
    """
    r = ctrl.set_current_dim_style(name, linear_scale_factor=linear_scale_factor)
    return _controller_message(r)


@document_scope()
def add_qdim(entity_handles: List[str], dimension_type: str = "continuous",
             layer: Optional[str] = None, placement_x: float = 0.0,
             placement_y: float = 0.0) -> str:
    """Create and read back a QDIM series at a WCS placement point in model space."""
    mode = dimension_type.strip().lower()
    types = {
        "continuous": ("AcDbRotatedDimension", "AcDbAlignedDimension"),
        "staggered": ("AcDbRotatedDimension", "AcDbAlignedDimension"),
        "baseline": ("AcDbRotatedDimension", "AcDbAlignedDimension"),
        "ordinate": ("AcDbOrdinateDimension",),
        "radius": ("AcDbRadialDimension",),
        "diameter": ("AcDbDiametricDimension",),
    }
    if mode not in types:
        return format_error(f"Choose a QDIM creation mode from {', '.join(types)}.")
    if not entity_handles:
        return format_error("QDIM needs at least one entity handle.")
    try:
        handles = list(dict.fromkeys(handle.strip().upper() for handle in entity_handles))
        additions = "".join(f"(ssadd {_lisp_handent(handle)} ss)" for handle in handles)
        point = _lisp_point((placement_x, placement_y, 0), "placement")
        if ctrl.get_variable("CMDACTIVE") != 0:
            raise ValueError("Wait for AutoCAD to become idle before running QDIM.")
        space = ctrl.doc.ModelSpace
        if int(ctrl.doc.GetVariable("CVPORT")) == 1:
            raise ValueError("QDIM requires an active model-space view.")
        kinds = ("AcDbCircle", "AcDbArc")
        if mode not in {"radius", "diameter"}:
            kinds += ("AcDbLine", "AcDbPolyline", "AcDb2dPolyline", "AcDbPoint", "AcDbEllipse", "AcDbSpline")
        for handle in handles:
            entity = _native_target(handle, *kinds)
            if entity.OwnerID != space.ObjectID:
                raise ValueError(f"Object {handle} must be in model space.")
        if error := _prepare_drawing_layer(ctrl, layer):
            return error
        # Keep ss local. command-s discards an incomplete command without leaving a prompt.
        command = (
            f'((lambda (ss) {additions} '
            f'(if (= (sslength ss) {len(handles)}) '
            f'(command-s "._QDIM" ss "" "_{mode}" "_non" (trans {point} 0 1)))) (ssadd))'
        )
        before = int(space.Count)
        reply = ctrl.run_lisp(command)
        if not reply.get("success"):
            raise ValueError(reply.get("message", "AutoCAD did not complete QDIM."))
        ctrl._record_write()
        if ctrl.get_variable("CMDACTIVE") != 0:
            raise ValueError("AutoCAD did not return to idle after QDIM.")
        created = []
        for index in range(before, int(space.Count)):
            handle = str(space.Item(index).Handle)
            native = ctrl.get_dimension_properties(handle)
            if not native.get("success") or native.get("entity_type") not in types[mode]:
                raise ValueError(f"Unexpected QDIM result at {handle}. Inspect the drawing before retrying.")
            created.append(handle)
        if not created:
            raise ValueError("No new native dimensions were found after QDIM.")
        return format_success(f"Created {len(created)} native dimensions", type=mode, handles=created)
    except Exception as exc:
        return format_error(f"QDIM failed: {exc}")


@document_scope()
def _chain_dimension(x, y, z, layer, base_handle, *, baseline: bool) -> str:
    """Construct a single aligned dimension without entering an interactive command."""
    try:
        if not all(math.isfinite(v) for v in (x, y, z)):
            raise ValueError("The requested point must be finite.")
        recent = getattr(ctrl, "_aligned_dimensions", None)
        if base_handle is None:
            if not isinstance(recent, _AlignedDimensions) or not same_document(recent.document, ctrl.acad.ActiveDocument):
                raise ValueError("Provide base_handle for an aligned dimension in the active drawing.")
            base_handle = recent.latest
            space = recent.document.ModelSpace
            if space.Count == 0 or str(space.Item(space.Count - 1).Handle).upper() != base_handle.upper():
                raise ValueError("The previous dimension is no longer the last entity. Provide base_handle.")
        if not base_handle.strip():
            raise ValueError("base_handle cannot be blank.")
        info = ctrl.get_dimension_properties(base_handle)
        if not info.get("success"):
            raise ValueError(info.get("message", "Missing dimension."))
        if info.get("entity_type") != "AcDbAlignedDimension":
            raise ValueError("Use an aligned dimension created with add_linear_dimension as the base.")
        first, second = info.get("extension_line_1_point"), info.get("extension_line_2_point")
        # A style may displace the text above the line. Reusing that position
        # as the next line point accumulates a vertical error at every step.
        line = info.get("dimension_line_point")
        if not line and isinstance(recent, _AlignedDimensions) and same_document(recent.document, ctrl.doc):
            line = recent.line_point(base_handle, info)
        if not first or not second or not line:
            raise ValueError("Cannot verify the base dimension line. Use a recent unchanged add_linear_dimension.")
        if any(abs(p[2] - z) > 1e-6 for p in (first, second, line)):
            raise ValueError("Use coplanar XY dimensions at the same elevation.")
        dx, dy = second[0] - first[0], second[1] - first[1]
        length = math.hypot(dx, dy)
        if length <= 1e-6:
            raise ValueError("The base dimension has no direction.")
        nx, ny = -dy / length, dx / length
        start = first if baseline else second
        offset = (line[0] - first[0]) * nx + (line[1] - first[1]) * ny
        if baseline:
            spacing = float(ctrl.doc.GetVariable("DIMDLI"))
            scale = float(ctrl.doc.GetVariable("DIMSCALE"))
            if not math.isfinite(spacing * scale) or spacing <= 0 or scale < 0:
                raise ValueError("The drawing needs a positive baseline spacing.")
            offset += math.copysign(spacing * (scale or 1.0), offset)
        along = ((x - start[0]) * dx + (y - start[1]) * dy) / length
        if abs(along) <= 1e-6:
            raise ValueError("The requested point yields zero projected length.")
        tx = start[0] + dx * along / (2 * length) + nx * offset
        ty = start[1] + dy * along / (2 * length) + ny * offset
        # Off-axis extension origins need a projected measurement along the original axis.
        if abs((x - start[0]) * nx + (y - start[1]) * ny) > 1e-6:
            if error := _prepare_drawing_layer(ctrl, layer):
                return error
            dim = ctrl.add_dimension_rotated(tuple(start), (x, y, z), (tx, ty, z), math.degrees(math.atan2(dy, dx)))
            handle, error = _extract_handle_or_error(dim, "Add chained dimension")
            if error:
                return error
            return _dimension_readback(
                handle, "Chained dimension", "Added projected dimension", abs(along),
                kind="AcDbRotatedDimension", origins=(start, (x, y, z)),
            )
        return add_linear_dimension(start[0], start[1], x, y, tx, ty, z, z, z, layer)
    except Exception as exc:
        return format_error(f"Could not build chained dimension: {exc}")


def add_baseline_dimension(x: float, y: float, z: float = 0.0,
                            layer: Optional[str] = None, base_handle: Optional[str] = None) -> str:
    """Add one dimension from the first extension point, offset by the drawing's baseline spacing."""
    return _chain_dimension(x, y, z, layer, base_handle, baseline=True)


def add_continue_dimension(x: float, y: float, z: float = 0.0,
                            layer: Optional[str] = None, base_handle: Optional[str] = None) -> str:
    """Continue from the second extension point of a known aligned dimension."""
    return _chain_dimension(x, y, z, layer, base_handle, baseline=False)


@document_scope()
def draw_wipeout(p1_x: float, p1_y: float, p2_x: float, p2_y: float,
                 p3_x: Optional[float] = None, p3_y: Optional[float] = None,
                 p4_x: Optional[float] = None, p4_y: Optional[float] = None,
                 layer: Optional[str] = None) -> str:
    """创建区域覆盖 (Wipeout) — 用空白区域覆盖背后的对象。

    非常适合在密集的图纸中创建清晰的标注空间。
    支持指定 3 点（三角形）或 4 点（四边形）多边形。

    Args:
        p1_x,p1_y: 第一个顶点
        p2_x,p2_y: 第二个顶点
        p3_x,p3_y: 第三个顶点（可选）
        p4_x,p4_y: 第四个顶点（可选）
        layer:     图层名称
    """
    if p3_x is None or p3_y is None:
        return format_error("draw_wipeout 至少需要 3 个顶点；两个点不能定义有效遮罩区域")
    if (p4_x is None) != (p4_y is None):
        return format_error("区域覆盖失败: 第四个顶点需要同时指定 X 和 Y。")
    points = [(p1_x, p1_y), (p2_x, p2_y), (p3_x, p3_y)]
    if p4_x is not None and p4_y is not None:
        points.append((p4_x, p4_y))
    dispatched = False
    try:
        point_expr = " ".join(f'"_non" (trans {_lisp_point(p, "vertex")} 0 1)' for p in points)
        # Translate near the origin before taking the area of the triangle or quadrilateral.
        vectors = [(x - p1_x, y - p1_y) for x, y in points[1:]]
        area2 = math.fsum(x * v - y * u for (x, y), (u, v) in zip(vectors, vectors[1:]))
        if not area2 or not math.isfinite(area2):
            raise ValueError("遮罩区域面积必须为非零有限值。")
        if ctrl.get_variable("CMDACTIVE") != 0:
            raise ValueError("Wait for AutoCAD to become idle before WIPEOUT.")
        space = ctrl.doc.PaperSpace if int(ctrl.doc.GetVariable("CVPORT")) == 1 else ctrl.doc.ModelSpace
        if error := _prepare_drawing_layer(ctrl, layer):
            return error
        before = int(space.Count)
        dispatched = True
        reply = ctrl.run_lisp(f'(command-s "._WIPEOUT" {point_expr} "")')
        if not reply.get("success"):
            raise ValueError(reply.get("message") or "WIPEOUT failed.")
        if ctrl.get_variable("CMDACTIVE") != 0:
            raise ValueError("AutoCAD did not return to idle after WIPEOUT.")
        if int(space.Count) != before + 1:
            raise ValueError("Expected one new object after WIPEOUT.")
        created = space.Item(before)
        if created.ObjectName != "AcDbWipeout":
            raise ValueError("The new object is not a native wipeout.")
        ctrl._record_write()
        return format_success("已创建区域覆盖", vertices=len(points), handle=created_handle(created))
    except Exception as exc:
        warning = " 未确认创建结果，请先检查图纸再重试。" if dispatched else ""
        return format_error(f"区域覆盖失败: {exc}{warning}")


def add_arc_dimension(center_x: float, center_y: float,
                       start_x: float, start_y: float,
                       end_x: float, end_y: float,
                       text_x: float, text_y: float,
                       layer: Optional[str] = None) -> str:
    """添加弧长标注（标注圆弧的弧长而不是弦长或角度）。

    弧长标注在尺寸数字上方显示圆弧符号 ⌒。

    Args:
        center_x, center_y: 圆心坐标
        start_x, start_y:   圆弧起点
        end_x, end_y:       圆弧终点
        text_x, text_y:     标注文字位置
        layer:              图层名称
    """
    if error := _prepare_drawing_layer(ctrl, layer):
        return error
    center, origins = (center_x, center_y, 0), ((start_x, start_y, 0), (end_x, end_y, 0))
    dim = ctrl.add_dimension_arc(center, *origins, (text_x, text_y, 0))
    handle, error = _extract_handle_or_error(dim, "Add arc length dimension")
    if error:
        return error
    return _dimension_readback(
        handle, "Arc length dimension", "已添加弧长标注",
        kind="AcDbArcDimension", origins=origins, center=center,
    )


def add_3point_angular_dimension(vertex_x: float, vertex_y: float,
                                    ref1_x: float, ref1_y: float,
                                    ref2_x: float, ref2_y: float,
                                    text_x: float, text_y: float,
                                    layer: Optional[str] = None) -> str:
    """添加三点角度标注（通过三个点定义的角度进行标注）。

    不需要圆心。适合标注非圆弧的夹角。

    Args:
        vertex_x, vertex_y: 角度顶点坐标
        ref1_x, ref1_y:     第一条角度参照线端点
        ref2_x, ref2_y:     第二条角度参照线端点
        text_x, text_y:     标注文字位置
        layer:              图层名称
    """
    if error := _prepare_drawing_layer(ctrl, layer):
        return error
    vertex, origins = (vertex_x, vertex_y, 0), ((ref1_x, ref1_y, 0), (ref2_x, ref2_y, 0))
    dim = ctrl.add_dimension_3point_angular(vertex, *origins, (text_x, text_y, 0))
    handle, error = _extract_handle_or_error(dim, "Add 3-point angular dimension")
    if error:
        return error
    return _dimension_readback(
        handle, "3-point angular dimension", "已添加三点角度标注",
        kind="AcDb3PointAngularDimension", origins=origins, center=vertex,
    )


def _native_target(handle: str, *allowed: str):
    entity = ctrl._get_entity(handle)
    if entity is None:
        raise ValueError(f"Object {handle} was not found.")
    if str(entity.Handle).upper() != handle.strip().upper() or entity.ObjectName not in allowed:
        raise ValueError(f"Expected {' or '.join(allowed)} at handle {handle}.")
    return entity


def _failed_edit(message: str, attempted: bool) -> str:
    if attempted:
        # A failed setter may have applied its value. Stale the scan without
        # marking an empty undo group as safe to undo.
        record_document_write()
        message = f"{message.rstrip('.')}. Inspect the drawing before retrying."
    return format_error(message)


def _matches_point(actual, expected) -> bool:
    return actual is not None and len(actual) == 3 and math.dist(actual, expected) <= 1e-6


def _same_dimension_line(before, after) -> bool:
    """An anchor can slide on its line or arc without moving the dimension itself."""
    start, end = before.get("dimension_line_point"), after.get("dimension_line_point")
    if start is None or _matches_point(end, start):
        return True
    if end is None:
        return False
    kind = before["entity_type"]
    if kind == "AcDbArcDimension" and before.get("center") is not None:
        center = before["center"]
        return math.isclose(math.dist(start, center), math.dist(end, center), rel_tol=0, abs_tol=1e-6)
    if kind == "AcDbAlignedDimension":
        first = before.get("extension_line_1_point")
        second = before.get("extension_line_2_point")
        if first is None or second is None or math.dist(first, second) <= 1e-6:
            return False
        direction = [b - a for a, b in zip(first, second)]
    elif kind == "AcDbRotatedDimension" and before.get("rotation") is not None:
        angle = before["rotation"]
        direction = [math.cos(angle), math.sin(angle), 0.0]
    else:
        return False
    axis_length = math.hypot(*direction)
    delta = [b - a for a, b in zip(start, end)]
    along = sum(d * u for d, u in zip(delta, direction)) / axis_length
    return _matches_point(delta, [along * u / axis_length for u in direction])


def _dimension_movement(value):
    if type(value) is not int or value not in (0, 1, 2):
        raise ValueError(f"Invalid TextMovement {value!r}. Expected 0, 1 or 2.")
    return value


def _dimension_text_point(entity):
    # Scanned points are rounded. Use the native doubles to distinguish a
    # repeated request from a real move smaller than the geometry tolerance.
    point = tuple(entity.TextPosition)
    if len(point) != 3 or not all(type(v) in (int, float) and math.isfinite(v) for v in point):
        raise ValueError("Cannot read a finite WCS TextPosition.")
    return point


def _dimension_edit_receipt(message, info, *, existing=False):
    return format_success(
        message, handle=info["handle"], measurement=info["measurement"],
        text_override=info.get("text_override"), text_position=info.get("text_position"),
        text_movement=info.get("text_movement"), existing=existing,
    )


@document_scope()
def _edit_dimension(handle: str, *, text: Optional[str] = None, position=None,
                    with_leader: Optional[bool] = None) -> str:
    """Verify the target before writing and the native measurement and changed property afterwards."""
    attempted = False
    try:
        before = ctrl.get_dimension_properties(handle)
        if not before.get("success"):
            return format_error(before.get("message", f"Missing dimension {handle}."))
        entity = _native_target(handle, before["entity_type"])
        movement = _dimension_movement(before["text_movement"]) if "text_movement" in before else None
        if position is None:
            if not isinstance(before.get("text_override"), str):
                raise ValueError("Cannot read TextOverride on this dimension.")
            if before["text_override"] == text:
                return _dimension_edit_receipt("标注文字覆盖已为指定值，未改动", before, existing=True)
            attempted = True
            entity.TextOverride = text
            ctrl._record_write()
        else:
            if "text_position" not in before or movement is None:
                raise ValueError("Cannot read TextPosition and TextMovement on this dimension.")
            original = _dimension_text_point(entity)
            moving = original != position
            # Only mode 0 moves the dimension line. Modes 1 and 2 move text
            # independently, respectively with and without a leader.
            desired = movement
            if with_leader is not None:
                desired = 1 if with_leader else 2
            elif moving and movement == 0:
                desired = 2
            if not moving and desired == movement:
                before["text_position"] = list(original)
                return _dimension_edit_receipt("标注文字已在指定位置，未改动", before, existing=True)
            target = to_variant_point(*position) if moving else None
            attempted = True
            if movement != desired:
                movement = desired
                entity.TextMovement = movement
                ctrl._record_write()
                if _dimension_movement(entity.TextMovement) != movement:
                    raise ValueError("TextMovement did not change. TextPosition was not written.")
            if moving:
                entity.TextPosition = target
                ctrl._record_write()
        entity.Update()
        after = ctrl.get_dimension_properties(handle)
        if not after.get("success"):
            raise ValueError(after.get("message", "Could not read back the dimension."))
        if after["entity_type"] != before["entity_type"] or not math.isclose(
            after["measurement"], before["measurement"], abs_tol=1e-6, rel_tol=0
        ):
            raise ValueError("Dimension type or measurement changed during the text edit.")
        for key in ("extension_line_1_point", "extension_line_2_point", "definition_point",
                    "normal", "angle_vertex", "extension_line_1_start", "extension_line_2_start",
                    "override_center", "jog_location",
                    "center", "chord_point", "chord_point_1", "chord_point_2"):
            if key in before and not _matches_point(after.get(key), before[key]):
                raise ValueError(f"Dimension geometry changed during the text edit ({key}).")
        if not _same_dimension_line(before, after):
            raise ValueError("Dimension geometry changed during the text edit (dimension_line_point).")
        for key in ("style_name", "linear_scale_factor"):
            if key in before and before[key] != after.get(key):
                raise ValueError(f"Dimension style changed during the text edit ({key}).")
        if movement is not None and _dimension_movement(after.get("text_movement")) != movement:
            raise ValueError("Dimension TextMovement did not match native readback.")
        if position is None:
            if after.get("text_override") != text:
                raise ValueError("Dimension text override did not match native readback.")
            message = "已设置标注文字覆盖" if text else "已恢复自动测量值"
        else:
            actual = _dimension_text_point(_native_target(handle, before["entity_type"]))
            if (moving and actual == original) or not _matches_point(actual, position):
                raise ValueError("Dimension text position did not match native readback.")
            if after.get("text_override") != before.get("text_override"):
                raise ValueError("Dimension text override changed during repositioning.")
            after["text_position"] = list(actual)
            message = "已移动标注文字" if moving else "已设置标注文字引线模式"
        return _dimension_edit_receipt(message, after)
    except Exception as exc:
        return _failed_edit(f"Dimension {handle} text edit failed: {exc}", attempted)


def set_dimension_text_override(handle: str, text: str) -> str:
    """Replace dimension text. Use <> to include the measurement or an empty string to restore it."""
    if not valid_dimension_text(text):
        return format_error("TextOverride requires up to 256 characters without embedded NULs.")
    return _edit_dimension(handle, text=text)


def set_dimension_text_position(
    handle: str,
    text_x: float,
    text_y: float,
    text_z: float = 0.0,
    with_leader: Optional[bool] = None,
) -> str:
    """Move dimension text in WCS. Omit with_leader to retain existing leader behavior."""
    if with_leader is not None and type(with_leader) is not bool:
        return format_error("with_leader must be a boolean or null.")
    position = (text_x, text_y, text_z)
    if not all(math.isfinite(v) for v in position):
        return format_error("TextPosition requires a finite WCS point.")
    return _edit_dimension(handle, position=position, with_leader=with_leader)


def get_dimension_measurement(handle: str) -> str:
    """获取标注的实际测量值（原始测量数据，不包含覆盖文字）。

    Args:
        handle: 标注实体句柄
    """
    import json
    info = ctrl.get_dimension_properties(handle)
    if not info.get("success", False):
        return format_error(info.get("message", f"未找到标注实体 {handle}"))
    info.pop("success", None)
    if info.get("rotation") is not None:
        info["rotation"] = float(info["rotation"]) * 180.0 / 3.141592653589793
    return json.dumps(info, indent=2, ensure_ascii=False)


@document_scope()
def set_text_alignment(handle: str, alignment: int,
                       align_x: Optional[float] = None,
                       align_y: Optional[float] = None,
                       align_z: float = 0.0) -> str:
    """Align TEXT or MTEXT using the 0–14 TEXT alignment codes and an optional WCS anchor."""
    if type(alignment) is not int or alignment not in range(15):
        return format_error("Use an integer alignment code from 0 to 14.")
    if (align_x is None) != (align_y is None):
        return format_error("Provide both align_x and align_y.")
    point = (align_x, align_y, align_z) if align_x is not None else None
    if point and not all(math.isfinite(v) for v in point):
        return format_error("The alignment point must be finite.")
    attempted = False
    try:
        ent = _native_target(handle, "AcDbText", "AcDbMText")
        insertion = tuple(ent.InsertionPoint)
        if ent.ObjectName == "AcDbMText":
            # MTEXT has nine attachment points. Preserve the existing row for horizontal-only codes.
            if alignment in (3, 5):
                return format_error("Aligned and Fit are only supported by single-line TEXT.")
            if alignment <= 2:
                attachment = ((ent.AttachmentPoint - 1) // 3) * 3 + alignment + 1
            else:
                attachment = 5 if alignment == 4 else alignment - 5
            attempted = True
            ent.AttachmentPoint = attachment
            ctrl._record_write()
            if point:
                ent.InsertionPoint = to_variant_point(*point)
            ent.Update()
            ent = _native_target(handle, "AcDbMText")
            if ent.AttachmentPoint != attachment or (point and not _matches_point(ent.InsertionPoint, point)):
                raise ValueError("MTEXT attachment or insertion point readback mismatch.")
            return format_success("已设置多行文字对齐方式", handle=handle, attachment_point=attachment)

        if alignment in (3, 5):
            if not point or math.dist(insertion, point) <= 1e-6:
                return format_error("Aligned and Fit require a second point distinct from the insertion point.")
        if point is None:
            point = insertion if ent.Alignment in (0, 3, 5) else tuple(ent.TextAlignmentPoint)
        attempted = True
        ent.Alignment = alignment
        ctrl._record_write()
        # TextAlignmentPoint is read-only for left-justified TEXT. Fit and Aligned use both points.
        if alignment in (0, 3, 5):
            ent.InsertionPoint = to_variant_point(*(point if alignment == 0 else insertion))
        if alignment:
            ent.TextAlignmentPoint = to_variant_point(*point)
        ent.Update()
        ent = _native_target(handle, "AcDbText")
        actual = ent.TextAlignmentPoint if alignment else ent.InsertionPoint
        if ent.Alignment != alignment or not _matches_point(actual, point):
            raise ValueError("TEXT alignment or anchor readback mismatch.")
        if alignment in (3, 5) and not _matches_point(ent.InsertionPoint, insertion):
            raise ValueError("The first alignment point changed.")
        return format_success("已设置文字对齐方式", handle=handle, alignment=alignment, alignment_point=list(actual))
    except Exception as exc:
        return _failed_edit(f"Text alignment failed on {handle}: {exc}", attempted)


@document_scope()
def set_text_properties(handle: str, oblique_angle: Optional[float] = None,
                        scale_factor: Optional[float] = None,
                        style_name: Optional[str] = None, text: Optional[str] = None) -> str:
    """Edit one TEXT or MTEXT by handle. Only TEXT supports width and obliquing."""
    if text is not None and (not text.strip() or "\x00" in text):
        return format_error("Text must be nonempty and cannot contain a NUL byte.")
    if oblique_angle is None and scale_factor is None and style_name is None and text is None:
        return format_error("Specify at least one text property.")
    if oblique_angle is not None and not -85 <= oblique_angle <= 85:
        return format_error("Oblique angle must be between -85 and 85 degrees.")
    if scale_factor is not None and (not math.isfinite(scale_factor) or scale_factor <= 0):
        return format_error("Width scale must be finite and positive.")
    if style_name is not None and not style_name.strip():
        return format_error("Text style name cannot be blank.")
    attempted = False
    try:
        ent = _native_target(handle, "AcDbText", "AcDbMText")
        kind = ent.ObjectName
        if kind == "AcDbMText" and (oblique_angle is not None or scale_factor is not None):
            return format_error("MTEXT supports style_name and text. ObliqueAngle and ScaleFactor apply to TEXT.")
        if text is not None and kind == "AcDbText" and (len(text) > 256 or "\r" in text or "\n" in text):
            return format_error("Use one line of up to 256 characters for TEXT.")
        changed = {}
        attempted = True
        if style_name is not None:
            ent.StyleName = style_name
            ctrl._record_write()
            changed["style_name"] = style_name
        if oblique_angle is not None:
            ent.ObliqueAngle = math.radians(oblique_angle)
            ctrl._record_write()
            changed["oblique_angle"] = oblique_angle
        if scale_factor is not None:
            ent.ScaleFactor = scale_factor
            ctrl._record_write()
            changed["scale_factor"] = scale_factor
        if text is not None:
            ent.TextString = text
            ctrl._record_write()
            changed["text"] = text
        ent.Update()
        ent = _native_target(handle, kind)
        if text is not None and ent.TextString != text:
            raise ValueError("TextString readback mismatch.")
        if style_name is not None and ent.StyleName.casefold() != style_name.casefold():
            raise ValueError("StyleName readback mismatch.")
        if oblique_angle is not None:
            # AutoCAD may normalize a negative angle to its positive equivalent.
            difference = math.remainder(ent.ObliqueAngle - math.radians(oblique_angle), math.tau)
            if not math.isclose(difference, 0, abs_tol=1e-8):
                raise ValueError("ObliqueAngle readback mismatch.")
        if scale_factor is not None and not math.isclose(ent.ScaleFactor, scale_factor, rel_tol=1e-8):
            raise ValueError("ScaleFactor readback mismatch.")
        return format_success("已更新文字属性", handle=handle, changed=changed)
    except Exception as exc:
        return _failed_edit(f"Text properties failed on {handle}: {exc}", attempted)
