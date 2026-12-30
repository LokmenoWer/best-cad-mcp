"""Model explicit dependencies and captured handles without changing COM dispatch order."""

from __future__ import annotations

from typing import Any, Iterator

from .plan_contract import HANDLE_LIST_ARGS, MULTI_OUTPUT_OPS, NO_OUTPUT_OPS

# These edits return their input entity. Copies, mirrors, offsets and arrays
# also take a handle, but their outputs have independent lifetimes.
_IN_PLACE_TARGET = {
    "move_entity": "handle",
    "rotate_entity": "handle",
    "scale_entity": "handle",
    "set_entity_properties": "handle",
    "set_dimension_text_override": "handle",
    "set_dimension_text_position": "handle",
    "hatch_add_boundary": "handle",
    "edit_table_cell": "table_handle",
    "format_table": "table_handle",
}
_DELETE_OPS = frozenset({"delete_entity", "delete_entities"})


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value.strip()
    elif isinstance(value, dict):
        for child in value.values():
            yield from _strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child)


def dependency_graph(plan: dict) -> list[dict]:
    """A postcondition can check its own output. It never becomes a self edge."""
    producers = {}
    nodes = []
    for index, step in enumerate(plan["steps"]):
        step_id = step.get("step_id") or f"step_{index + 1}"
        op = step["op"]
        parents = dict.fromkeys(step.get("depends_on", ()))
        for ref in _strings([step.get("args"), step.get("postconditions")]):
            if ref in producers:
                parents[producers[ref]] = None
        name = str(step.get("save_as") or "").strip()
        if name:
            producers[name] = step_id
        nodes.append({
            "step_id": step_id,
            "depends_on": list(parents),
            "output": "none" if op in NO_OUTPUT_OPS else "handles" if op in MULTI_OUTPUT_OPS else "handle",
            "save_as": name or None,
        })
    return nodes


def failure_impact(graph: list[dict], step_id: str) -> dict:
    """Distinguish operations depending on a failure from other steps stopped by fail-fast."""
    affected = {step_id}
    dependent = []
    stopped = []
    seen = False
    for node in graph:
        name = node["step_id"]
        if name == step_id:
            seen = True
        elif seen:
            stopped.append(name)
            if affected.intersection(node["depends_on"]):
                dependent.append(name)
                affected.add(name)
    return {"failed_step_id": step_id, "dependent_steps": dependent, "not_run": stopped}


def deleted_handle_errors(plan: dict) -> list[dict]:
    """Reject deleted entities in later inputs, checks and returned feature bindings."""
    if not any(step["op"] in _DELETE_OPS for step in plan["steps"]):
        return []
    deleted: dict[str, str] = {}
    aliases: dict[str, tuple[str, ...]] = {}
    variables = plan.get("variables", {})
    errors = []

    def identities(value: Any) -> Iterator[str]:
        for text in _strings(value):
            if text in aliases:
                yield from aliases[text]
            elif text.startswith("$") and text[1:] in variables:
                yield from (v.upper() for v in _strings(variables[text[1:]]))
            elif text:
                yield text if text.startswith("$") else text.upper()

    def check(path: str, values: Any) -> None:
        for handle in identities(values):
            if handle in deleted:
                errors.append({"path": path, "message": f"{handle} was already deleted by {deleted[handle]}."})

    for index, step in enumerate(plan["steps"]):
        args = step.get("args", {})
        step_id = step.get("step_id") or f"step_{index + 1}"
        for key in args:
            if key in HANDLE_LIST_ARGS or key in ("handle", "table_handle"):
                check(f"steps[{index}].args.{key}", args[key])
            if key == "feature_refs" and args[key]:
                refs = args[key]
                if isinstance(refs, str):
                    refs = variables[refs.strip()[1:]]
                for ref in refs:
                    if isinstance(ref, str):
                        ref = variables[ref.strip()[1:]]
                    check(f"steps[{index}].args.feature_refs", ref["handle"])
        target = _IN_PLACE_TARGET.get(step["op"])
        name = str(step.get("save_as") or "").strip()
        if target and name:
            # Flatten once, including edits of prior outputs that have no native handle yet.
            aliases[name] = tuple(identities(args.get(target)))
        if step["op"] in _DELETE_OPS:
            for handle in identities(args.get("handle", args.get("handles"))):
                deleted.setdefault(handle, step_id)
        for j, condition in enumerate(step.get("postconditions", [])):
            check(f"steps[{index}].postconditions[{j}].target", condition.get("target"))
    for key in ("postconditions", "preserve"):
        for j, item in enumerate(plan.get(key, [])):
            check(f"{key}[{j}].target", item.get("target"))
    for name, ref in plan.get("bindings", {}).items():
        check(f"bindings.{name}", ref)
    for index, box in enumerate(plan.get("annotation_boxes", [])):
        check(f"annotation_boxes[{index}].handles", box.get("handles"))
    return errors


def native_access(plan: dict, *, track_outputs: bool = False) -> list[tuple[set[str], set[str]]]:
    """Existing native inputs and mutations. New copies never alias their source."""
    variables, aliases = plan.get("variables", {}), {}
    result = []

    def identities(value):
        for text in _strings(value):
            if text in aliases:
                yield from aliases[text]
            elif text.startswith("$"):
                yield from (v.upper() for v in _strings(variables.get(text[1:])))
            elif text:
                yield text.upper()

    for step in plan["steps"]:
        op, args = step["op"], step.get("args", {})
        access = {key: set(identities(value)) for key, value in args.items()
                  if key in HANDLE_LIST_ARGS or key in ("handle", "table_handle")}
        inputs = set().union(*access.values())
        writes = set()
        target = _IN_PLACE_TARGET.get(op)
        if target:
            writes.update(access.get(target, ()))
        elif op in _DELETE_OPS or op in ("fillet_polyline", "chamfer_polyline", "create_block"):
            writes.update(inputs)
        refs = args.get("feature_refs")
        if isinstance(refs, str):
            refs = variables.get(refs.strip()[1:])
        for ref in refs or ():
            if isinstance(ref, str):
                ref = variables.get(ref.strip()[1:])
            if isinstance(ref, dict):
                inputs.update(identities(ref.get("handle")))
        for condition in step.get("postconditions", []):
            inputs.update(identities(condition.get("target")))
        name = str(step.get("save_as") or "").strip()
        if name:
            # Private output symbols are useful for sibling failure analysis.
            # They are never sent to AutoCAD or presented as native handles.
            aliases[name] = writes.copy() if target else ({name} if track_outputs else set())
        result.append((inputs, writes))
    return result
