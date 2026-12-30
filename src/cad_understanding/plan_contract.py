"""Single allowlist and strict argument contracts for CADPlan operations."""

from __future__ import annotations

import inspect
import math
import os
from functools import lru_cache
from importlib import import_module
from typing import Any, Callable, get_type_hints

from pydantic import BaseModel, ConfigDict, ValidationError, create_model

from .result import error_result


class InvalidPlan(ValueError):
    def __init__(self, path, message, **details):
        self.result = error_result("CAD plan validation failed.", data={
            "valid": False, "errors": [{"path": path, "message": message}], **details,
        }, next_tools=["dry_run_cad_plan"])
        super().__init__(message)


_MODULE_OPERATIONS = {
    "drawing_tools": (
        "draw_line",
        "draw_arc",
        "draw_circle",
        "draw_donut",
        "draw_ellipse",
        "draw_ellipse_arc",
        "draw_rectangle",
        "draw_polyline",
        "draw_polygon",
        "draw_spline",
        "draw_text",
        "draw_mtext",
    ),
    "edit_tools": (
        "move_entity",
        "rotate_entity",
        "copy_entity",
        "delete_entity",
        "delete_entities",
        "scale_entity",
        "mirror_entity",
        "offset_entity",
        "array_rectangular",
        "array_polar",
        "set_entity_properties",
        "chamfer_polyline",
        "fillet_polyline",
    ),
    "layer_tools": ("create_layer", "set_current_layer"),
    "text_tools": ("add_mleader", "add_table", "edit_table_cell", "format_table"),
    "dimension_tools": (
        "add_linear_dimension",
        "add_radial_dimension",
        "add_diametric_dimension",
        "set_dimension_text_override",
        "set_dimension_text_position",
    ),
    "utility_tools": ("add_hatch",),
    "hatch_tools": ("hatch_add_boundary",),
    "block_tools": ("create_block", "insert_block"),
}
_BINDINGS = {op: module for module, ops in _MODULE_OPERATIONS.items() for op in ops}
SAFE_PLAN_OPS = frozenset(_BINDINGS)
DANGEROUS_OPS = frozenset({"send_command", "execute_sql_query", "execute_query", "purge_drawing", "audit_drawing"})
HANDLE_LIST_ARGS = frozenset({"handles", "boundary_handles", "entity_handles"})
MULTI_OUTPUT_OPS = frozenset({"array_rectangular", "array_polar", "draw_donut", "offset_entity"})
NO_OUTPUT_OPS = frozenset(
    {
        "create_layer",
        "set_current_layer",
        "delete_entity",
        "delete_entities",
        "create_block",
        "fillet_polyline",
        "chamfer_polyline",
    }
)
POINT_CONDITIONS = frozenset({"center", "start_point", "end_point", "text_position"})
POSTCONDITIONS = POINT_CONDITIONS | frozenset(
    {
        "exists",
        "closed",
        "entity_type",
        "radius",
        "diameter",
        "distance",
        "layer",
        "circle",
        "measurement",
        "text_override",
    }
)


def excluded_operation(plan: dict) -> dict | None:
    """Explicit exclusions override includes, profiles and nested compilation."""
    excluded = set(os.environ.get("CAD_MCP_TOOLS_EXCLUDE", "").replace(",", " ").split())
    steps = plan.get("steps")
    if excluded and isinstance(steps, list):
        for index, step in enumerate(steps):
            if isinstance(step, dict) and isinstance(step.get("op"), str) and step["op"] in excluded:
                return error_result("This plan contains an explicitly excluded operation.",
                                    data={"error_code": "operation_excluded", "step_index": index})
    return None


def valid_dimension_text(value: Any) -> bool:
    return isinstance(value, str) and len(value) <= 256 and "\x00" not in value


def valid_feature_refs(refs) -> bool:
    return isinstance(refs, list) and len(refs) == 2 and all(
        isinstance(ref, dict) and ref.keys() == {"handle", "snap"}
        and isinstance(ref["handle"], str) and ref["handle"].isalnum()
        and ref["snap"] in ("start", "end", "min", "max", "center")
        for ref in refs
    )


def valid_point(value: Any) -> bool:
    return isinstance(value, (tuple, list)) and len(value) in (2, 3) and all(map(finite_number, value))


def valid_circle(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and valid_point(value.get("center"))
        and finite_number(value.get("radius"))
        and value["radius"] > 0
        and isinstance(value.get("layer"), str)
        and bool(value["layer"].strip())
        and (
            "normal" not in value
            or (
                valid_point(value["normal"])
                and len(value["normal"]) == 3
                and math.isclose(math.hypot(*value["normal"]), 1.0, abs_tol=1e-8)
            )
        )
    )


_LINE_HINTS = {
    "start": "Use start_x/start_y/start_z fields instead of a start point array.",
    "end": "Use end_x/end_y/end_z fields instead of an end point array.",
}


def binding(op: str) -> Callable[..., Any]:
    module = import_module(f"src.cad_tools.{_BINDINGS[op]}")
    return getattr(module, op)


@lru_cache(maxsize=len(SAFE_PLAN_OPS))
def argument_model(op: str) -> type[BaseModel]:
    """Build once from the exact callable executed by the plan, without COM calls."""
    fn = binding(op)
    hints = get_type_hints(fn)
    fields = {}
    for name, param in inspect.signature(fn).parameters.items():
        default = ... if param.default is inspect.Parameter.empty else param.default
        fields[name] = (hints[name], default)
    config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    return create_model(f"{op}_args", __config__=config, **fields)


def coerce_handle_lists(raw: dict, resolved: dict) -> dict:
    """A single handle variable in a list slot denotes exactly one entity."""
    for key in HANDLE_LIST_ARGS.intersection(raw):
        if isinstance(raw[key], str) and raw[key].startswith("$") and isinstance(resolved.get(key), str):
            resolved[key] = [resolved[key]]
    return resolved


def finite_number(value: Any) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _geometry_errors(op: str, args: dict):
    for name, value in args.items():
        if value is None:
            continue
        if name in ("handle", "table_handle", "name", "layer", "pattern_name") and not value.strip():
            yield name, "Cannot be empty."
        if name in HANDLE_LIST_ARGS and (not value or any(not h.strip() for h in value)):
            yield name, "Expected one or more non-empty entity handles."
        if name in HANDLE_LIST_ARGS or name in ("handle", "table_handle"):
            handles = value if name in HANDLE_LIST_ARGS else [value]
            if any(h.strip().startswith("$") for h in handles):
                yield name, "Unresolved handle. Supply literal handles inside variables, not nested references."
        if name in ("from_point", "to_point", "base_point", "line_start", "line_end") and len(value) not in (2, 3):
            yield name, "Expected [x,y] or [x,y,z]."
        if (
            name
            in (
                "radius",
                "scale",
                "height",
                "text_height",
                "rows",
                "columns",
                "row_height",
                "column_width",
                "minimum_row_height",
                "linetype_scale",
                "outer_radius",
                "inner_radius",
            )
            and value <= 0
        ):
            yield name, "Must be greater than zero."
        if name in ("row", "col", "distance1", "distance2", "arrow_size") and value < 0:
            yield name, "Cannot be negative."
        if op == "insert_block" and name in ("x_scale", "y_scale", "z_scale") and value == 0:
            yield name, "A block scale factor cannot be zero."
    if op == "add_linear_dimension" and args.get("feature_refs") is not None:
        if not valid_feature_refs(args["feature_refs"]):
            yield "feature_refs", "Provide exactly two handle/snap pairs (start, end, center, min or max)."
        if ((args["x1"], args["y1"]) == (args["x2"], args["y2"])
                or args.get("z1", 0) != args.get("z2", 0)):
            yield "feature_refs", "Feature spans require distinct coplanar XY points."
    if op == "set_dimension_text_override" and not valid_dimension_text(args["text"]):
        yield "text", "TextOverride accepts up to 256 characters without embedded NULs."
    if op == "draw_line" and all(args.get(f"start_{axis}", 0) == args.get(f"end_{axis}", 0) for axis in "xyz"):
        yield "end_x", "The line must have two distinct endpoints."
    if op == "draw_rectangle" and (args["x1"] == args["x2"] or args["y1"] == args["y2"]):
        yield "x2", "The rectangle must have nonzero width and height."
    if op == "offset_entity" and args["distance"] == 0:
        yield "distance", "The offset distance cannot be zero."
    if op == "mirror_entity" and args["line_start"][:2] == args["line_end"][:2]:
        yield "line_end", "The mirror line needs two distinct XY points."
    if op == "array_rectangular" and args["rows"] * args["columns"] < 2:
        yield "columns", "A rectangular array needs at least two members."
    if op == "draw_donut" and args["inner_radius"] >= args["outer_radius"]:
        yield "inner_radius", "Inner radius must be smaller than outer radius."
    if op in ("draw_ellipse", "draw_ellipse_arc"):
        if not 0 < args["radius_ratio"] <= 1:
            yield "radius_ratio", "Expected a ratio in (0, 1]."
        if not args["major_x"] and not args["major_y"]:
            yield "major_x", "The major axis cannot be zero."
    if op == "draw_polygon" and args["sides"] < 3:
        yield "sides", "A polygon needs at least three sides."
    if op == "add_table" and args.get("cell_alignment") is not None and not 1 <= args["cell_alignment"] <= 9:
        yield "cell_alignment", "Expected AcCellAlignment from 1 to 9."
    if op == "draw_polyline" and (len(args["points"]) < 4 or len(args["points"]) % 2):
        yield "points", "Expected at least two XY pairs."
    if op == "draw_spline" and (len(args["fit_points"]) < 6 or len(args["fit_points"]) % 3):
        yield "fit_points", "Expected at least two XYZ triples."
    if op == "add_mleader":
        pts = args["points"]
        flat = len(pts) >= 6 and len(pts) % 3 == 0 and all(map(finite_number, pts))
        nested = len(pts) >= 2 and all(
            isinstance(p, (list, tuple)) and len(p) in (2, 3) and all(map(finite_number, p)) for p in pts
        )
        if not (flat or nested):
            yield "points", "Expected two or more XYZ triples or nested XY/XYZ points."
    if op == "copy_entity" and (args.get("from_point") is None) != (args.get("to_point") is None):
        yield "from_point", "Provide both displacement points or neither."
    if op == "set_entity_properties" and not any(v is not None for k, v in args.items() if k != "handle"):
        yield "handle", "At least one property must be specified."
    if op == "array_polar" and args["count"] < 2:
        yield "count", "A polar array needs at least two members."


def argument_errors(op: str, args: dict, index: int) -> list[dict[str, str]]:
    prefix = f"steps[{index}].args"
    # JSON transports fixed-length tuples as arrays.
    values = {
        k: tuple(v) if k in ("start_tangent", "end_tangent") and isinstance(v, list) else v for k, v in args.items()
    }
    try:
        argument_model(op).model_validate(values)
    except ValidationError as exc:
        errors = []
        for error in exc.errors(include_input=False, include_url=False):
            name = ".".join(map(str, error["loc"]))
            message = error["msg"]
            if error["type"] == "missing":
                message = f"{op} requires argument {name}."
            elif error["type"] == "extra_forbidden":
                message = f"{op} does not support argument {name}."
                if op == "draw_line" and name in _LINE_HINTS:
                    message += " " + _LINE_HINTS[name]
            errors.append({"path": f"{prefix}.{name}", "message": message})
        return errors
    return [{"path": f"{prefix}.{key}", "message": message} for key, message in _geometry_errors(op, args)]
