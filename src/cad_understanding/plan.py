"""Guarded CAD plan DSL with variables, dry-run, and transactional execution."""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.com_errors import classify_com_error
from src.document_scope import DocumentChangedError, document_scope
from src.operation_result import failure_message as tool_result_failure_message
from src.operation_result import output_handles as parse_tool_result_handles
from src.operation_result import source_handles

from .annotation_boxes import valid_box
from .plan_verification import NewHighSeverity, PlanVerification, capture_preserved, check_condition
from .plan_verification import fresh_scan as fresh_scan
from .plan_graph import dependency_graph, failure_impact, deleted_handle_errors, native_access
from .plan_compiler import Compilation, compile_plan
from .result import ToolResult, error_result, ok_result
from .plan_contract import (
    DANGEROUS_OPS,
    InvalidPlan,
    HANDLE_LIST_ARGS,
    MULTI_OUTPUT_OPS,
    NO_OUTPUT_OPS,
    POSTCONDITIONS,
    POINT_CONDITIONS,
    valid_point,
    valid_circle,
    valid_dimension_text,
    SAFE_PLAN_OPS,
    argument_errors,
    excluded_operation,
    binding,
    coerce_handle_lists,
    finite_number,
)

VARIABLE_RE = re.compile(r"^\$[A-Za-z_][A-Za-z0-9_]*$")
_EXTENSIONS = frozenset({"geometry_refs", "review", "parameters", "derived", "replan"})


def _tool_dispatch() -> Dict[str, Callable[..., Any]]:
    return {op: binding(op) for op in SAFE_PLAN_OPS}


def _normalize_plan(plan: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "plan_id": str(plan.get("plan_id") or ""),
        "description": str(plan.get("description") or ""),
        "units": str(plan.get("units") or "drawing_units"),
        "variables": dict(plan.get("variables") or {}),
        **{key: plan[key] for key in _EXTENSIONS if key in plan},
        "steps": list(plan.get("steps") or []),
        "constraints": list(plan.get("constraints") or []),
        "preconditions": list(plan.get("preconditions", [])),
        "postconditions": list(plan.get("postconditions", [])),
        "preserve": list(plan.get("preserve", [])),
        "bindings": dict(plan.get("bindings", {})),
        **({"annotation_boxes": plan["annotation_boxes"]} if plan.get("annotation_boxes") else {}),
        "design_snapshot": plan.get("design_snapshot"),
        **({"drawing_scope": plan["drawing_scope"]} if "drawing_scope" in plan else {}),
        **({"workflow_patch": plan["workflow_patch"]} if "workflow_patch" in plan else {}),
        "risk_level": str(plan.get("risk_level") or "medium"),
        "requires_confirmation": bool(plan.get("requires_confirmation", True)),
        "allow_dangerous": bool(plan.get("allow_dangerous", False)),
    }


def _var_name(value: str) -> str:
    return value[1:] if value.startswith("$") else value


def _hatch_steps(steps: list[dict]) -> tuple[list[dict], dict[int, int]]:
    """Fold a legacy first outer loop into AddHatch, retaining both receipts.

    Leave the caller's plan unchanged. The regular variable and argument checks
    then require all boundary geometry to be available at the creation step.
    """
    prepared = list(steps)
    pending: dict[str, int] = {}
    attached_by: dict[int, int] = {}
    for index, step in enumerate(steps):
        args = step.get("args", {})
        name = (step.get("save_as") or "").strip()
        if step.get("op") == "add_hatch" and args.get("boundary_handles") is None and name:
            pending[name] = index
        elif step.get("op") == "hatch_add_boundary" and isinstance(args.get("handle"), str):
            create = pending.pop(args["handle"], None)
            if create is not None:
                creation = steps[create]
                prepared[create] = {
                    **creation,
                    "args": {**creation.get("args", {}), "boundary_handles": args.get("boundary_handles")},
                }
                attached_by[index] = create
    return prepared, attached_by


def _resolve_value(value: Any, state: Dict[str, Any], allow_future: bool = False) -> Tuple[Any, List[str]]:
    unresolved: List[str] = []
    if isinstance(value, str) and VARIABLE_RE.match(value.strip()):
        name = _var_name(value.strip())
        if name in state:
            return state[name], []
        if allow_future:
            return {"unresolved_variable": value}, [name]
        return value, [name]
    if isinstance(value, dict):
        resolved: Dict[str, Any] = {}
        for key, nested in value.items():
            resolved_value, nested_unresolved = _resolve_value(nested, state, allow_future=allow_future)
            resolved[key] = resolved_value
            unresolved.extend(nested_unresolved)
        return resolved, unresolved
    if isinstance(value, list):
        resolved_list = []
        for nested in value:
            resolved_value, nested_unresolved = _resolve_value(nested, state, allow_future=allow_future)
            resolved_list.append(resolved_value)
            unresolved.extend(nested_unresolved)
        return resolved_list, unresolved
    return value, []


def resolve_plan_variables(plan: Dict[str, Any], state: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    normalized = _normalize_plan(plan or {})
    runtime_state = {**normalized["variables"], **(state or {})}
    resolved_steps = []
    unresolved_by_step: Dict[str, List[str]] = {}
    for index, step in enumerate(normalized["steps"]):
        step_id = str(step.get("step_id") or f"step_{index + 1}")
        args, unresolved = _resolve_value(step.get("args", {}) or {}, runtime_state, allow_future=True)
        resolved_steps.append({**step, "step_id": step_id, "args": args})
        if unresolved:
            unresolved_by_step[step_id] = sorted(set(unresolved))
        save_as = str(step.get("save_as") or "").strip()
        if VARIABLE_RE.match(save_as):
            runtime_state[_var_name(save_as)] = {"unresolved_future_handle": save_as, "from_step": step_id}
    return {
        "plan": {**normalized, "steps": resolved_steps},
        "state": runtime_state,
        "unresolved_by_step": unresolved_by_step,
    }


_PLAN_FIELDS = frozenset(
    {
        *_EXTENSIONS,
        "plan_id",
        "description",
        "steps",
        "units",
        "variables",
        "constraints",
        "risk_level",
        "requires_confirmation",
        "allow_dangerous",
        "bindings",
        "annotation_boxes",
        "preconditions",
        "postconditions",
        "preserve",
        "design_snapshot",
        "drawing_scope",
        "workflow_patch",
        "metadata",
        "alternatives",
        "dry_run_available",
        "affected_handles",
    }
)
_STEP_FIELDS = frozenset(
    {
        "ref_args",
        "step_id",
        "op",
        "args",
        "save_as",
        "depends_on",
        "writes",
        "postconditions",
        "expect",
        "risk_level",
        "rationale",
        "description",
        "metadata",
    }
)


def _shape_errors(plan: Any) -> List[Dict[str, str]]:
    """Reject malformed containers before iterating, normalizing, or touching CAD."""
    if not isinstance(plan, dict):
        return [{"path": "plan", "message": "Expected a CADPlan object."}]
    errors = [
        {"path": str(k), "message": "Unsupported plan field. Put descriptive information in metadata."}
        for k in plan
        if k not in _PLAN_FIELDS
    ]
    for field, kind in (
        ("variables", dict),
        ("steps", list),
        ("constraints", list),
        ("preconditions", list),
        ("postconditions", list),
        ("preserve", list),
        ("bindings", dict),
        ("annotation_boxes", list),
        ("requires_confirmation", bool),
        ("allow_dangerous", bool),
    ):
        if field in plan and not isinstance(plan[field], kind):
            errors.append({"path": field, "message": f"Expected {kind.__name__}."})
    if errors:
        return errors
    for key in ("preconditions", "postconditions", "preserve", "annotation_boxes"):
        for i, item in enumerate(plan.get(key, [])):
            if not isinstance(item, dict):
                errors.append({"path": f"{key}[{i}]", "message": "Expected an object."})
    if plan.get("design_snapshot") is not None:
        snapshot = plan["design_snapshot"]
        if not isinstance(snapshot, dict) or any(
            not isinstance(snapshot.get(k), str) or not snapshot[k]
            for k in ("workspace_id", "drawing_id", "scan_id", "fingerprint", "layer")
        ):
            errors.append({"path": "design_snapshot", "message": "Expected a snapshot from compile_cad_workflow."})
    if "drawing_scope" in plan:
        scope = plan["drawing_scope"]
        if (not isinstance(scope, dict) or scope.keys() != {"workspace_id", "drawing_id"}
                or not all(isinstance(v, str) and v.strip() for v in scope.values())
                or plan.get("design_snapshot") is not None):
            errors.append({"path": "drawing_scope", "message": "Expected one workspace and drawing identity."})
    for name in plan.get("variables", {}):
        if not isinstance(name, str) or not VARIABLE_RE.fullmatch(f"${name}"):
            errors.append({"path": "variables", "message": "Variable keys must be identifiers without $."})
    for i, step in enumerate(plan.get("steps", [])):
        path = f"steps[{i}]"
        if not isinstance(step, dict):
            errors.append({"path": path, "message": "Step must be an object."})
            continue
        for key in step.keys() - _STEP_FIELDS:
            errors.append(
                {
                    "path": f"{path}.{key}",
                    "message": "Unsupported step field. Put preconditions and preserve on the plan.",
                }
            )
        expect = step.get("expect")
        if (
            isinstance(expect, dict)
            and "entity_type" in expect
            and (
                not isinstance(expect["entity_type"], str)
                or not expect["entity_type"].strip()
                or (isinstance(step.get("op"), str) and step["op"] in NO_OUTPUT_OPS)
            )
        ):
            errors.append(
                {
                    "path": f"{path}.expect.entity_type",
                    "message": "Expected an entity type on a handle-producing operation.",
                }
            )
        for key, kind in (
            ("args", dict),
            ("ref_args", dict),
            ("depends_on", list),
            ("postconditions", list),
            ("expect", dict),
            ("writes", bool),
            ("step_id", str),
            ("save_as", str),
            ("op", str),
        ):
            if key in step and not isinstance(step[key], kind):
                errors.append({"path": f"{path}.{key}", "message": f"Expected {kind.__name__}."})
        if isinstance(step.get("postconditions"), list):
            for j, condition in enumerate(step["postconditions"]):
                if not isinstance(condition, dict):
                    errors.append({"path": f"{path}.postconditions[{j}]", "message": "Expected a condition object."})
    return errors


def _condition_errors(conditions: list[dict], prefix: str, state: dict) -> list[dict]:
    errors = []
    for i, condition in enumerate(conditions):
        path = f"{prefix}[{i}]"
        resolved, missing = _resolve_value(condition, state)
        kind = resolved.get("type")
        target = resolved.get("target")
        value = resolved.get("value")
        tolerance = resolved.get("tolerance", 1e-6)
        if condition.keys() - {"target", "type", "value", "tolerance"}:
            message = "Use only target, type, value and tolerance in a condition."
        elif missing:
            message = f"Unknown condition variable: {missing}."
        elif kind == "open_boundary" and prefix == "preconditions":
            if (isinstance(target, str) and target.strip() and isinstance(value, str)
                    and re.fullmatch(r"boundary_[0-9a-f]{16}", value) and "tolerance" not in resolved):
                continue
            message = "Use the exact open boundary signature from the repair proposal."
        elif not isinstance(kind, str) or kind not in POSTCONDITIONS:
            message = f"Unsupported postcondition: {kind}."
        elif not (isinstance(target, str) and target.strip()) and not (
            kind == "exists" and isinstance(target, list) and target and all(isinstance(h, str) and h for h in target)
        ):
            message = "Expected a target handle."
        elif kind in POINT_CONDITIONS and not valid_point(value):
            message = "Expected a finite XY or XYZ point."
        elif kind == "circle" and not valid_circle(value):
            message = "Expected a circle with a center, a positive radius and a layer."
        elif kind == "closed" and not isinstance(value, bool):
            message = "Expected a boolean closed value."
        elif kind == "exists" and "value" in resolved and value is not True:
            message = "Only positive existence checks are supported."
        elif kind in {"radius", "diameter", "distance", "measurement"} and not finite_number(value):
            message = "Expected a finite numeric value."
        elif kind == "text_override" and not valid_dimension_text(value):
            message = "Expected the exact TextOverride string, including an empty string for automatic text."
        elif kind in {"layer", "entity_type"} and (not isinstance(value, str) or not value):
            message = "Expected a non-empty value."
        elif not finite_number(tolerance) or tolerance < 0:
            message = "Tolerance must be finite and nonnegative."
        else:
            continue
        errors.append({"path": path, "message": message})
    return errors


def _prepare_plan(plan: dict) -> tuple[ToolResult, Compilation | None]:
    errors = _shape_errors(plan)
    if errors:
        return error_result("CAD plan validation failed.", data={"errors": errors, "valid": False}), None
    normalized = _normalize_plan(plan)
    if blocked := excluded_operation(normalized):
        return blocked, None
    if "workflow_patch" in normalized:
        from .workflow_patch import valid_patch_plan

        patch_source = ({k: v for k, v in normalized.items() if k not in ("replan", "review")}
                        if "replan" in normalized else normalized)
        if not valid_patch_plan(patch_source):
            return InvalidPlan("workflow_patch", "Patch changed. Recompile the original request.").result, None
    if not (_EXTENSIONS.intersection(plan) or any("ref_args" in s for s in normalized["steps"])):
        return _validate_native(normalized), None
    try:
        compiled = compile_plan(normalized)
        validation = _validate_native(compiled.native)
        if validation["ok"]:
            compiled.validate_sources()
        else:
            validation["data"].pop("plan", None)
        return validation, compiled
    except InvalidPlan as exc:
        return exc.result, None


def validate_cad_plan(plan: Dict[str, Any]) -> ToolResult:
    validation, compiled = _prepare_plan(plan)
    if compiled and validation["ok"]:
        # A client round-trip must retain the uncompiled expression and source guards.
        validation["data"].update(plan=compiled.source, **compiled.diagnostics())
    return validation


def _validate_native(normalized: dict) -> ToolResult:
    if blocked := excluded_operation(normalized):
        return blocked
    errors = []
    steps, _ = _hatch_steps(normalized["steps"])
    if not steps:
        errors.append({"path": "steps", "message": "Plan must contain at least one step."})
    state = dict(normalized["variables"])
    errors.extend(_condition_errors(normalized["preconditions"], "preconditions", state))
    for index, protection in enumerate(normalized["preserve"]):
        properties = protection.get("properties")
        target = protection.get("target")
        tolerance = protection.get("tolerance", 1e-6)
        if (
            protection.keys() - {"target", "properties", "tolerance"}
            or not isinstance(target, str)
            or not target.strip()
            or target.strip().startswith("$")
            or not isinstance(properties, list)
            or not properties
            or any(not isinstance(k, str) or k not in POSTCONDITIONS - {"exists"} for k in properties)
            or not finite_number(tolerance)
            or tolerance < 0
        ):
            errors.append(
                {
                    "path": f"preserve[{index}]",
                    "message": "Provide a native handle, supported properties and a nonnegative tolerance.",
                }
            )
    seen = set()
    for index, step in enumerate(steps):
        path = f"steps[{index}]"
        step_id = step.get("step_id") or f"step_{index + 1}"
        op = step.get("op", "")
        if step_id in seen:
            errors.append({"path": f"{path}.step_id", "message": f"Duplicate step_id {step_id}."})
        for dep in step.get("depends_on", []):
            if not isinstance(dep, str) or dep not in seen:
                errors.append({"path": f"{path}.depends_on", "message": f"Dependency {dep} must precede {step_id}."})
        seen.add(step_id)
        if op not in SAFE_PLAN_OPS:
            label = "disallowed" if op in DANGEROUS_OPS else "unknown or unsupported"
            errors.append({"path": f"{path}.op", "message": f"{op} is {label} in CAD plans."})
            continue
        if not step.get("writes", True):
            errors.append(
                {"path": f"{path}.writes", "message": f"{op} writes to the DWG. Remove manual review placeholders."}
            )
        raw = step.get("args", {})
        resolved, missing = _resolve_value(raw, state)
        if missing:
            for ref in sorted(set(missing)):
                errors.append(
                    {"path": f"{path}.args", "message": f"Unknown variable ${ref} referenced before definition."}
                )
        else:
            errors.extend(argument_errors(op, coerce_handle_lists(raw, resolved), index))
            if op == "add_hatch" and resolved.get("boundary_handles") is None:
                errors.append(
                    {
                        "path": f"{path}.args.boundary_handles",
                        "message": "Add a closed boundary with boundary_handles or follow save_as with hatch_add_boundary.",
                    }
                )
        save_as = str(step.get("save_as") or "").strip()
        if save_as:
            name = _var_name(save_as)
            if not VARIABLE_RE.fullmatch(save_as) or name in state or op in NO_OUTPUT_OPS:
                errors.append(
                    {"path": f"{path}.save_as", "message": "Expected a new $variable and a handle-producing operation."}
                )
            else:
                # Static stand-ins preserve cardinality without looking up any live objects.
                state[name] = ["F0"] if op in MULTI_OUTPUT_OPS else "F0"
        errors.extend(_condition_errors(step.get("postconditions", []), f"{path}.postconditions", state))
    errors.extend(_condition_errors(normalized["postconditions"], "postconditions", state))
    for i, box in enumerate(normalized.get("annotation_boxes", [])):
        resolved, missing = _resolve_value(box, state)
        if missing or not valid_box(resolved):
            errors.append({"path": f"annotation_boxes[{i}]",
                           "message": "Expected bbox [xmin,ymin,xmax,ymax] and optional known owner handles."})
    for name, ref in normalized["bindings"].items():
        handle, missing = _resolve_value(ref, state)
        if not isinstance(name, str) or not name or missing or not isinstance(handle, str) or not handle.strip():
            errors.append({"path": f"bindings.{name}", "message": "Each feature must reference a single known handle."})
    if not errors:
        errors.extend(deleted_handle_errors(normalized))
    data = {"plan": normalized, "errors": errors, "warnings": [], "valid": not errors}
    if errors:
        return error_result("CAD plan validation failed.", data=data)
    return ok_result("CAD plan is valid.", data=data, next_tools=["dry_run_cad_plan", "execute_cad_plan"])


def _expected_entity_type(op: str) -> Optional[str]:
    mapping = {
        "draw_line": "AcDbLine",
        "draw_arc": "AcDbArc",
        "draw_circle": "AcDbCircle",
        "draw_donut": "AcDbCircle",
        "draw_ellipse": "AcDbEllipse",
        "draw_ellipse_arc": "AcDbEllipse",
        "draw_rectangle": "AcDbPolyline",
        "draw_polyline": "AcDbPolyline",
        "draw_polygon": "AcDbPolyline",
        "draw_spline": "AcDbSpline",
        "draw_text": "AcDbText",
        "draw_mtext": "AcDbMText",
        "add_mleader": "AcDbMLeader",
        "add_table": "AcDbTable",
        "insert_block": "AcDbBlockReference",
        "add_hatch": "AcDbHatch",
        "add_linear_dimension": "AcDbAlignedDimension",
        "add_radial_dimension": "AcDbRadialDimension",
        "add_diametric_dimension": "AcDbDiametricDimension",
    }
    return mapping.get(op)


def _handles_from_args(args: Dict[str, Any]) -> List[str]:
    handles = []
    for ref in args.get("feature_refs") or []:
        if isinstance(ref, dict) and isinstance(ref.get("handle"), str):
            handles.append(ref["handle"])
    for key in ("handle", "table_handle", "target_handle", "tool_handle"):
        if args.get(key) and not isinstance(args.get(key), dict):
            handles.append(str(args[key]))
    for key in ("handles", "boundary_handles", "inner_handles", "cutting_handles", "entity_handles"):
        if isinstance(args.get(key), list):
            handles.extend(str(handle) for handle in args[key] if not isinstance(handle, dict))
    return handles


def _uses_existing_handles(plan: dict) -> bool:
    """Distinguish references to the drawing from outputs of this validated plan."""
    if plan["preconditions"] or plan["preserve"]:
        return True
    outputs = {step["save_as"].strip() for step in plan["steps"] if step.get("save_as")}

    def existing(value):
        if isinstance(value, list):
            return any(existing(item) for item in value)
        return isinstance(value, str) and value.strip() not in outputs

    if any(existing(value) for value in plan["bindings"].values()):
        return True
    if any(existing(box.get("handles", [])) for box in plan.get("annotation_boxes", [])):
        return True
    for step in plan["steps"]:
        for name, value in step.get("args", {}).items():
            if name == "feature_refs" and value:
                refs, _ = _resolve_value(value, plan["variables"])
                if any(existing(ref["handle"]) for ref in refs):
                    return True
            if (name in HANDLE_LIST_ARGS or name in ("handle", "table_handle")) and existing(value):
                return True
        if any(existing(c["target"]) for c in step.get("postconditions", [])):
            return True
    return any(existing(c["target"]) for c in plan["postconditions"])


def dry_run_cad_plan(plan: Dict[str, Any]) -> ToolResult:
    validation, compiled = _prepare_plan(plan)
    if not validation["ok"]:
        return validation
    normalized = validation["data"]["plan"]
    prepared, attached_by = _hatch_steps(normalized["steps"])
    preview = {**normalized, "steps": prepared}
    resolved = resolve_plan_variables(preview)
    steps = []
    affected_handles: List[str] = []
    access = native_access(preview) if compiled else []
    for index, step in enumerate(resolved["plan"]["steps"]):
        # Apply the same scalar-to-list conversion as validation and execution.
        # A single variable in delete_entities.handles must appear in the review.
        args = coerce_handle_lists(prepared[index].get("args", {}), step.get("args", {}) or {})
        handles = sorted(access[index][1]) if compiled else _handles_from_args(args)
        affected_handles.extend(handles)
        op = step.get("op")
        save_as = str(step.get("save_as") or "")
        steps.append(
            {
                "step_id": step.get("step_id"),
                "op": op,
                "would_modify_dwg": index not in attached_by and bool(step.get("writes", True)),
                **({"attached_by": steps[attached_by[index]]["step_id"]} if index in attached_by else {}),
                "affected_handles": handles,
                **({"read_handles": sorted(access[index][0].union(compiled.handles(index)))} if compiled else {}),
                "expected_entity_type": step.get("expect", {}).get("entity_type") or _expected_entity_type(op),
                "args": args,
                "save_as": save_as or None,
                "unresolved_variables": resolved["unresolved_by_step"].get(step.get("step_id"), []),
                "postconditions": step.get("postconditions", []),
            }
        )
    return ok_result(
        f"Dry-run completed for {len(steps)} CAD plan steps. No DWG changes were made.",
        data={
            "plan_id": normalized["plan_id"],
            **({"reviewed_plan": compiled.reviewed(), **compiled.diagnostics()} if compiled else {}),
            **({"patch": {k: v for k, v in normalized["workflow_patch"].items() if k != "seal"}}
               if "workflow_patch" in normalized else {}),
            "steps": steps,
            "constraints": normalized.get("constraints", []),
            "dependency_graph": dependency_graph(preview),
            "preconditions": normalized["preconditions"],
            "postconditions": normalized["postconditions"],
            "preserve": normalized["preserve"],
            "bindings": normalized["bindings"],
            "annotation_boxes": normalized.get("annotation_boxes", []),
            "design_snapshot": normalized["design_snapshot"],
            **({"drawing_scope": normalized["drawing_scope"]} if "drawing_scope" in normalized else {}),
            "risk_level": normalized.get("risk_level", "medium"),
            "requires_confirmation": True,
            "variable_state": resolved["state"],
            "unresolved_by_step": resolved["unresolved_by_step"],
        },
        handles=sorted(set(affected_handles)),
        warnings=["Dry-run is static and does not call AutoCAD."],
        next_tools=["execute_cad_plan"],
    )


@document_scope()
def display_plan_targets(preview: ToolResult, mode: str) -> ToolResult:
    """Opt into a native display after the normal static review. Never start a run."""
    from src.cad_tools import query_tools
    from .workflow import check_design_snapshot

    data = preview["data"]
    handles = sorted(
        {
            h.strip().upper()
            for step in data["steps"]
            if step["would_modify_dwg"]
            for h in step["affected_handles"]
        }
    )
    if mode not in ("show", "clear") or not handles or any(not re.fullmatch("[0-9A-F]+", h) for h in handles):
        return error_result(
            "Display requires show or clear and existing entity handles. "
            "Omit target_display for a static review of new geometry."
        )
    try:
        snapshot = data["design_snapshot"]
        scope = snapshot or data.get("drawing_scope") or data.get("geometry")
        if scope and scope["workspace_id"] != query_tools.db.get_context().workspace_id:
            raise DocumentChangedError("The reviewed design belongs to a different workspace.")
        expected = scope["drawing_id"] if scope else query_tools.db.get_scan_drawing_id()
        if not expected:
            raise ValueError("No current scan for the proposed targets.")
        # A document-info read can switch the cache to a different document.
        # Pin the live target before consulting that drawing's scan state.
        query_tools._sync_db_active_drawing(expected_drawing_id=expected)
        if snapshot:
            check_design_snapshot(snapshot, fresh=False)
        else:
            scan = query_tools.db.get_scan_state()
            if not scan or scan.get("stale"):
                raise ValueError("No current scan for the proposed targets.")
        if mode == "show":
            if data.get("reviewed_plan"):
                validation, compiled = _prepare_plan(data["reviewed_plan"])
                if not validation["ok"] or not compiled:
                    raise ValueError("The review is no longer valid.")
                compiled.verify_native()
            for guard in data["preconditions"]:
                if not _check_postcondition(guard, data["variable_state"])["ok"]:
                    raise ValueError("A required native property changed before target display.")
        confirmed = query_tools.ctrl.preview_targets(handles, show=mode == "show")
        if confirmed != handles:
            raise RuntimeError("AutoCAD did not confirm the requested selection.")
    except Exception as exc:
        return error_result(
            f"Target display could not be confirmed. {exc}",
            data={"error_code": "target_display_failed", "plan_id": data["plan_id"]},
            next_tools=["get_document_info", "scan_all_entities", "dry_run_cad_plan"],
        )
    return ok_result(
        f"AutoCAD accepted the {mode} request for {len(handles)} existing targets. No plan steps ran.",
        data={**data, "target_display": {"mode": mode, "handles": handles}},
        handles=preview["handles"],
        warnings=["Highlight is temporary. Hidden or off-screen entities may not be visible."],
        next_tools=preview["next_tools"],
    )


def _compact_failure_message(message: str, limit: int = 500) -> str:
    text = " ".join(str(message or "").split())
    if len(text) <= limit:
        return text
    return text[: limit - 15] + "...[truncated]"


def _save_step_outputs(
    step: Dict[str, Any], result: Any, state: Dict[str, Any], all_handles: List[str]
) -> Dict[str, Any]:
    handles = parse_tool_result_handles(result)
    all_handles.extend(handles)
    save_as = str(step.get("save_as") or "").strip()
    saved_value: Any = None
    if save_as and VARIABLE_RE.match(save_as):
        if not handles:
            raise ValueError(f"{step['op']} returned no handle for {save_as}. Rescan before continuing.")
        saved_value = handles if step["op"] in MULTI_OUTPUT_OPS or len(handles) != 1 else handles[0]
        state[_var_name(save_as)] = saved_value
    return {
        "handles": handles,
        "source_handles": source_handles(result),
        "save_as": save_as or None,
        "saved_value": saved_value,
    }


def _check_postcondition(condition: dict, state: dict) -> dict:
    resolved, missing = _resolve_value(condition, state)
    if missing:
        return {"ok": False, "postcondition": condition, "reason": f"Unresolved variables: {missing}"}
    return check_condition(resolved)


def _verify_bindings(refs: dict, state: dict, checks: list[dict]) -> tuple[dict, str | None]:
    """Do not issue a reusable feature identity for a missing, duplicated or unverified handle."""
    if not refs:
        return {}, None
    from src.cad_tools import query_tools
    from .workflow import feature_binding_id

    handles, missing = _resolve_value(refs, state)
    if missing or not all(isinstance(h, str) and h.strip() for h in handles.values()):
        raise RuntimeError("Each feature needs exactly one native handle.")
    normalized = {name: h.strip().upper() for name, h in handles.items()}
    if len(set(normalized.values())) != len(normalized):
        raise RuntimeError("Two features resolved to the same native handle.")
    verified = {
        c["postcondition"]["target"].upper()
        for c in checks
        if c["ok"] and isinstance(c["postcondition"]["target"], str)
    }
    for handle in normalized.values():
        if handle not in verified:
            checks.append(check_condition({"target": handle, "type": "exists"}))
    return normalized, feature_binding_id(query_tools.db, normalized)


def _transaction_begin(enabled: bool) -> Dict[str, Any]:
    if not enabled:
        return {"enabled": False, "ok": True, "message": "transaction disabled"}
    try:
        from src.cad_tools import file_tools

        return file_tools.begin_undo_group("CADPlan")
    except Exception as exc:
        return {"enabled": True, "ok": False, "message": f"begin undo group failed: {exc}"}


def _transaction_end(enabled: bool) -> Dict[str, Any]:
    if not enabled:
        return {"enabled": False, "ok": True, "message": "transaction disabled"}
    try:
        from src.cad_tools import file_tools

        return file_tools.end_undo_group("CADPlan")
    except Exception as exc:
        return {"enabled": True, "ok": False, "message": f"end undo group failed: {exc}"}


def _transaction_rollback(enabled: bool) -> Dict[str, Any]:
    if not enabled:
        return {"enabled": False, "ok": False, "message": "transaction disabled"}
    try:
        from src.cad_tools import file_tools

        return file_tools.rollback_undo_group("CADPlan")
    except Exception as exc:
        return {"enabled": True, "ok": False, "message": f"rollback failed: {exc}"}


class PlanStepCOMError(RuntimeError):
    def __init__(self, message: str, classification: Dict[str, Any], attempts: List[Dict[str, Any]]):
        super().__init__(message)
        self.classification = classification
        self.attempts = attempts


def _invoke_plan_step(fn: Callable[..., Any], args: Dict[str, Any]) -> Tuple[Any, Dict[str, Any]]:
    # A tool can perform several writes before its final readback raises.
    # Only isolated reads may retry. Replaying fn here can duplicate CAD entities.
    try:
        result = fn(**args)
    except Exception as exc:
        error = classify_com_error(exc)
        raise PlanStepCOMError(str(exc), error, [{"attempt": 1, "error": error}]) from exc
    failure = tool_result_failure_message(result)
    error = classify_com_error(failure) if failure else None
    return result, {"attempts": [{"attempt": 1, "error": error}], "attempt_count": 1, "retried": False}


def _invalidate_plan_cache() -> None:
    from src.cad_tools import query_tools

    query_tools.db.mark_scan_stale()


def _readback_error(checks: list[dict]) -> dict | None:
    return next((c["com_error"] for c in checks if not c["ok"] and c.get("com_error")), None)


@document_scope(invalidate=_invalidate_plan_cache)
def execute_cad_plan(
    plan: Dict[str, Any],
    allow_modify: bool = False,
    transactional: bool = True,
    rollback_on_error: bool = True,
    rollback_on_high_severity_validation: bool = True,
    validate_after_each_step: bool = False,
    validate_after_plan: bool = True,
    rescan_after_plan: bool = False,
    export_view_after_plan: bool = False,
    request_id: Optional[str] = None,
    *,
    record_run: bool = False,
) -> ToolResult:
    validation, compiled = _prepare_plan(plan)
    if not validation["ok"]:
        from .plan_recovery import rejected_references

        rejected_references(validation["data"])
        return validation
    if allow_modify is not True:
        return error_result(
            "execute_cad_plan refused to modify the DWG because allow_modify is not true.",
            data={"plan_id": validation["data"]["plan"].get("plan_id")},
            next_tools=["dry_run_cad_plan"],
        )
    if compiled and ("review" not in compiled.source or request_id is None):
        return error_result("Use the unchanged reviewed_plan from dry_run_cad_plan and a new request_id.",
                            data={"error_code": "review_required", "replay_allowed": False},
                            next_tools=["dry_run_cad_plan"])
    normalized = validation["data"]["plan"]
    if "workflow_patch" in normalized and request_id is None:
        return error_result("Use a new request_id for patch execution.", data={"error_code": "invalid_request_id"})
    # Reserve exactly the steps that will be dispatched. Include the receipt
    # mapping in the request digest so a true second append stays distinguishable.
    prepared, attached_by = _hatch_steps(normalized["steps"])
    normalized = {**normalized, "steps": prepared}
    options = dict(
        transactional=transactional,
        rollback_on_error=rollback_on_error,
        rollback_on_high_severity_validation=rollback_on_high_severity_validation,
        validate_after_each_step=validate_after_each_step,
        validate_after_plan=validate_after_plan,
        rescan_after_plan=rescan_after_plan,
        export_view_after_plan=export_view_after_plan,
    )
    run = None
    journal = record_run or request_id is not None
    if journal or normalized.get("drawing_scope"):
        from src.cad_tools import query_tools
        from .run_history import PlanRun, RunConflict

        try:
            # Refuse a changed document before reserving a request ID. A failed
            # receipt must never be attributed to an unrelated active drawing.
            expected = None
            snapshot = (compiled and compiled.geometry) or normalized["design_snapshot"] or normalized.get("drawing_scope")
            if snapshot:
                if snapshot["workspace_id"] != query_tools.db.get_context().workspace_id:
                    raise DocumentChangedError("The reviewed design belongs to a different workspace.")
                expected = snapshot["drawing_id"]
            elif compiled and query_tools.db.get_context().drawing_name != "active":
                expected = query_tools.db.get_context().drawing_id
            elif _uses_existing_handles(normalized):
                expected = query_tools.db.get_scan_drawing_id()
            query_tools._sync_db_active_drawing(expected_drawing_id=expected)
            journal_options = {**options, "attached_by": attached_by} if attached_by else options
            if compiled:
                journal_options = {**journal_options, "review": compiled.token}
            if journal:
                run = PlanRun.start(query_tools.db, normalized, request_id, options=journal_options)
        except DocumentChangedError as exc:
            return error_result(
                str(exc),
                data={"error_code": "drawing_changed", "needs_rescan": True, "replay_allowed": False},
                next_tools=["scan_all_entities", "dry_run_cad_plan"],
            )
        except RunConflict as exc:
            return error_result(
                str(exc),
                data={"run_id": exc.run_id, "error_code": exc.code, "replay_allowed": False},
                next_tools=["get_cad_plan_run", "get_document_info", "scan_all_entities"],
            )
        except Exception as exc:
            return error_result(
                f"Could not register execution before writing: {exc}",
                next_tools=["get_document_info", "check_runtime_environment"],
            )

    result = _execute_validated(normalized, run=run, attached_by=attached_by, compiled=compiled, **options)
    diagnostics = None
    if not result["ok"]:
        from .plan_recovery import failure_report

        diagnostics = failure_report(normalized, result["data"], compiled, run)
        result["data"]["recovery"] = diagnostics
    if run is not None:
        result["data"]["run_id"] = run.run_id
        result["data"]["request_id"] = request_id
        try:
            run.finish(result, diagnostics=diagnostics)
        except Exception as exc:
            # Losing the final durable acknowledgement must never replay a COM write.
            return error_result(
                f"Could not finalize execution record: {exc}. Inspect the drawing before retrying.",
                data={
                    "run_id": run.run_id,
                    "request_id": request_id,
                    "execution_ok": result["ok"],
                    "needs_rescan": True,
                    "replay_allowed": False,
                },
                next_tools=["get_cad_plan_run", "get_document_info", "scan_all_entities"],
            )
    return result


def _execute_validated(
    normalized: dict,
    *,
    run,
    compiled: Compilation | None,
    attached_by: dict[int, int],
    transactional: bool,
    rollback_on_error: bool,
    rollback_on_high_severity_validation: bool,
    validate_after_each_step: bool,
    validate_after_plan: bool,
    rescan_after_plan: bool,
    export_view_after_plan: bool,
) -> ToolResult:
    dispatch = _tool_dispatch()
    state = dict(normalized.get("variables") or {})
    results = []
    handles: List[str] = []
    postcondition_results: List[Dict[str, Any]] = []
    verification = PlanVerification()

    def current_boxes():
        # A frame made by several steps becomes checkable when all its owners exist.
        resolved = (_resolve_value(box, state) for box in normalized.get("annotation_boxes", []))
        return [box for box, missing in resolved if not missing]

    snapshot = normalized["design_snapshot"]
    prechecks = []
    phase = "baseline"
    try:
        if snapshot:
            from .workflow import check_design_snapshot

            check_design_snapshot(snapshot, fresh=False)
        if validate_after_each_step or validate_after_plan:
            verification.capture_baseline(current_boxes())
        elif snapshot:
            verification.capture_baseline(None)
        if snapshot:
            check_design_snapshot(snapshot, fresh=True)
        phase = "preconditions"
        if compiled:
            compiled.verify_revision(verification.scans)
            compiled.verify_native()
        prechecks = [_check_postcondition(condition, state) for condition in normalized["preconditions"]]
        if any(not item["ok"] for item in prechecks):
            raise ValueError("A required native property did not match.")
        protected = capture_preserved(normalized["preserve"])
        guarded_circles = {}
        if snapshot or normalized.get("drawing_scope"):
            for check in prechecks:
                condition = check["postcondition"]
                if condition["type"] == "circle":
                    guarded_circles[condition["target"].upper()] = condition
    except Exception as exc:
        return error_result(
            f"CADPlan stopped before writing. {phase.capitalize()} validation failed: {exc}",
            data={"plan_id": normalized["plan_id"], "completed_steps": [], "phase": phase, "preconditions": prechecks,
                  "validation_summary": verification.summary(),
                  "com_error": _readback_error(prechecks) or classify_com_error(exc)},
            next_tools=["get_document_info", "scan_all_entities", "validate_geometry"],
        )
    transaction_status = _transaction_begin(transactional)
    if transactional and not transaction_status.get("ok"):
        return error_result(
            "CADPlan stopped before writing because the undo mark could not be opened.",
            data={
                "plan_id": normalized["plan_id"],
                "transaction_status": transaction_status,
                "phase": "begin_transaction",
                "validation_summary": verification.summary(),
                "com_error": classify_com_error(transaction_status.get("message")),
                "completed_steps": [],
                "rollback_status": None,
            },
            next_tools=["get_document_info", "check_runtime_environment"],
        )
    failed_step = None
    final_checks = []
    protected_checks = []
    bindings = {}
    binding_id = None
    failed_result = None
    failed_com_error: Optional[Dict[str, Any]] = None
    com_retry: Optional[Dict[str, Any]] = None
    rollback_status: Optional[Dict[str, Any]] = None
    try:
        for index, raw_step in enumerate(normalized["steps"]):
            phase = "prepare_step"
            step = {**raw_step, "step_id": raw_step.get("step_id") or f"step_{index + 1}"}
            com_retry = None
            op = step["op"]
            fn = dispatch.get(op)
            if fn is None:
                raise RuntimeError(f"Validated operation has no execution binding: {op}")
            args, unresolved = _resolve_value(step.get("args", {}) or {}, state, allow_future=False)
            if unresolved:
                raise RuntimeError(f"Unresolved variables at step {step.get('step_id')}: {unresolved}")
            args = coerce_handle_lists(step.get("args", {}), args)
            invalid = argument_errors(op, args, index)
            if invalid:
                raise ValueError(f"Invalid resolved arguments: {invalid}")
            if compiled and index:
                compiled.verify_native(index)
            if guarded_circles and op in ("scale_entity", "move_entity"):
                # A prior operation can yield control to an external editor.
                # In a move-then-scale design the approved pivot also moves.
                key = args["handle"].upper()
                guard = guarded_circles.pop(key, None)
                if guard is not None:
                    if index and not (check := check_condition(guard))["ok"]:
                        prechecks.append(check)
                        raise ValueError("The approved circle changed before this operation. Stop and rescan.")
                    if op == "move_entity":
                        guarded_circles[key] = {**guard, "value": {**guard["value"], "center": args["to_point"]}}
            if run is not None:
                run.before_step(index, step)
            phase = "dispatch"
            if index in attached_by:
                # The corresponding AddHatch already appended and verified the
                # outer loop. Preserve this step's save_as and native checks.
                created = results[attached_by[index]]
                if created["outputs"]["handles"] != [args["handle"]]:
                    raise RuntimeError("Hatch boundary does not match the native creation receipt.")
                result = {
                    "success": True,
                    "handle": args["handle"],
                    "attached_by": created["step_id"],
                    "count": len(args["boundary_handles"]),
                }
                com_retry = {"attempts": [], "attempt_count": 0, "retried": False}
            else:
                result, com_retry = _invoke_plan_step(fn, args)
            failure_message = tool_result_failure_message(result)
            if failure_message:
                failed_result = result
                failed_com_error = classify_com_error(failure_message)
                raise RuntimeError(f"{op} returned failure: {_compact_failure_message(failure_message)}")
            phase = "readback"
            output = _save_step_outputs(step, result, state, handles)
            step_postconditions = [
                _check_postcondition(postcondition, state) for postcondition in (step.get("postconditions", []) or [])
            ]
            if compiled:
                step_postconditions.extend(check_condition(c) for c in compiled.output_checks(index, args, output["handles"]))
            if expected_type := step.get("expect", {}).get("entity_type"):
                if not output["handles"]:
                    raise RuntimeError("Cannot verify the expected entity type without an output handle.")
                step_postconditions.extend(
                    check_condition({"type": "entity_type", "target": h, "value": expected_type})
                    for h in output["handles"]
                )
            postcondition_results.extend(step_postconditions)
            if any(item["ok"] is False for item in step_postconditions):
                failed_com_error = _readback_error(step_postconditions)
                raise RuntimeError(f"Postcondition failed at step {step.get('step_id')}")
            last_step = index + 1 == len(normalized["steps"])
            if last_step:
                phase = "final_checks"
                final_checks = [_check_postcondition(c, state) for c in normalized["postconditions"]]
                bindings, binding_id = _verify_bindings(normalized["bindings"], state, final_checks)
                protected_checks = [check_condition(c) for c in protected]
                if any(not c["ok"] for c in final_checks + protected_checks):
                    failed_com_error = _readback_error(final_checks + protected_checks)
                    raise RuntimeError("Final design or preservation checks failed. Inspect the failed conditions.")
            validate = validate_after_each_step or (last_step and validate_after_plan)
            if validate or (last_step and rescan_after_plan):
                phase = "verification_scan"
                scan = verification.scan(step["step_id"])
                if validate:
                    phase = "verification"
                    verification.check(step["step_id"], scan, current_boxes())
                else:
                    verification.artifacts["rescan"] = scan
            if run is not None:
                phase = "step_receipt"
                run.after_step(index, output)
            results.append(
                {
                    "step_id": step["step_id"],
                    "op": op,
                    "args": args,
                    "result": result,
                    "outputs": output,
                    "postconditions": step_postconditions,
                    "com_retry": com_retry,
                }
            )
    except Exception as exc:
        failed_step = step if "step" in locals() else None
        if isinstance(exc, PlanStepCOMError):
            failed_com_error = exc.classification
            com_retry = {
                "attempts": exc.attempts,
                "attempt_count": len(exc.attempts),
                "retried": len(exc.attempts) > 1,
            }
        elif failed_com_error is None:
            failed_com_error = classify_com_error(exc)
        rollback_requested = (
            rollback_on_high_severity_validation if isinstance(exc, NewHighSeverity) else rollback_on_error
        )
        if transactional and rollback_requested:
            rollback_status = _transaction_rollback(transactional)
        elif transactional:
            transaction_status["end"] = _transaction_end(True)
        warnings = ["Execution may have modified the DWG before failure."]
        try:
            _invalidate_plan_cache()
        except Exception as cache_error:
            warnings.append(f"Could not invalidate the scan: {cache_error}")
        return error_result(
            f"CAD plan execution failed at step {(failed_step or {}).get('step_id')}: {exc}",
            data={
                "plan_id": normalized["plan_id"],
                "completed_steps": results,
                "failed_step": failed_step,
                "phase": phase,
                "attempt_count": verification.scan_attempts if phase == "verification_scan" else 1,
                "impact": failure_impact(dependency_graph(normalized), failed_step["step_id"]) if failed_step else {},
                "needs_rescan": True,
                "replay_allowed": False,
                "preconditions": prechecks,
                "final_checks": final_checks,
                "preservation_checks": protected_checks,
                "validation_summary": verification.summary(),
                "after_artifacts": verification.artifacts,
                "failed_result": failed_result,
                "com_error": failed_com_error,
                "com_retry": com_retry,
                "rollback_status": rollback_status,
                "transaction_status": transaction_status,
                "postconditions": postcondition_results,
                "state": state,
            },
            warnings=warnings,
            next_tools=["scan_all_entities", "validate_geometry"],
        )
    end_status = _transaction_end(transactional)
    if not end_status.get("ok"):
        return error_result(
            "CADPlan writes finished but the undo mark could not be closed. Check the original drawing.",
            data={
                "plan_id": normalized["plan_id"],
                "completed_steps": results,
                "transaction_status": transaction_status,
                "end_transaction_status": end_status,
                "phase": "end_transaction",
                "validation_summary": verification.summary(),
                "com_error": classify_com_error(end_status.get("message")),
                "needs_rescan": True,
                "replay_allowed": False,
            },
            next_tools=["get_document_info", "scan_all_entities"],
        )
    after_artifacts = verification.artifacts
    after_warnings = []
    if verification.checks and verification.checks[-1]["high_count"]:
        after_warnings.append("Pre-existing high/critical issues remain. Review the validation report before saving.")
    if export_view_after_plan:
        try:
            from .view_grounding import export_view_image_with_mapping

            after_artifacts["view_snapshot"] = export_view_image_with_mapping()
        except Exception as exc:
            after_warnings.append(f"Post-plan view export failed: {exc}")
    return ok_result(
        f"Executed {len(results)} CAD plan steps.",
        data={
            "plan_id": normalized["plan_id"],
            "results": results,
            "state": state,
            "bindings": bindings,
            "binding_id": binding_id,
            "preconditions": prechecks,
            "final_checks": final_checks,
            "preservation_checks": protected_checks,
            "postconditions": postcondition_results,
            "transaction_status": transaction_status,
            "end_transaction_status": end_status,
            "validation_summary": verification.summary(),
            "after_artifacts": after_artifacts,
        },
        handles=handles,
        warnings=[
            "Execution modified the DWG through existing safe MCP tool implementations.",
            *after_warnings,
        ],
        next_tools=["scan_all_entities", "validate_geometry", "export_view_image_with_mapping"],
    )
