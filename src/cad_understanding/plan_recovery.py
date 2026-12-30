"""Bounded failure diagnostics. No suggestion to skip ahead or replay a write."""
from __future__ import annotations

from .plan_graph import dependency_graph, native_access
from .run_history import _HANDLE, _label

_LIMIT = 32


def _report(failed, invalid, handles, dependent, stopped, unconfirmed, parameters, manual):
    candidates = sorted(h for h in handles if isinstance(h, str) and _HANDLE.fullmatch(h))
    return {
        "failed_step_id": _label(failed) or None,
        "invalid_references": [{"name": _label(k), "reason": invalid[k]} for k in sorted(invalid)[:_LIMIT]],
        "dependent_steps": [_label(x) for x in dependent[:_LIMIT]],
        "other_not_run": [_label(x) for x in stopped[:_LIMIT]],
        "unconfirmed_steps": [_label(x) for x in unconfirmed[:_LIMIT]],
        "affected_parameters": sorted(parameters)[:_LIMIT],
        "rescan": {"mode": "replace", "inspect_handles": candidates[:_LIMIT]},
        "truncated": any(len(values) > _LIMIT for values in (invalid, dependent, stopped, handles, parameters)),
        "manual_review": manual,
        "replay_allowed": False,
    }


def rejected_references(data):
    items = data.get("geometry", {}).get("results", {})
    invalid = {name: item["status"] for name, item in items.items() if item.get("status") != "valid"}
    if invalid:
        data["recovery"] = _report(None, invalid, set(), [], [], [], [], True)


def failure_report(plan, data, compiled, run):
    """Trace known aliases and transitive failures, retaining the original impact contract."""
    graph = dependency_graph(plan)
    access = native_access(plan, track_outputs=True)
    failed = (data.get("failed_step") or {}).get("step_id")
    completed = len(data.get("completed_steps", []))
    invalid = dict(compiled.invalid) if compiled else {}
    if data.get("phase") == "baseline" and plan.get("design_snapshot"):
        invalid["design_snapshot"] = "baseline_unverified"
    damaged, inspect = set(), set()
    for result in data.get("completed_steps", []):
        inspect.update(result["outputs"].get("handles", []))
    for field in ("preconditions", "postconditions", "preservation_checks", "final_checks"):
        for check in data.get(field, []):
            if not check["ok"]:
                targets = check.get("postcondition", {}).get("target")
                for target in targets if isinstance(targets, list) else [targets]:
                    if isinstance(target, str) and _HANDLE.fullmatch(target):
                        damaged.add(target.upper())
                        invalid[target.upper()] = "condition_failed"
    affected, parameters = set(), set()
    if compiled:
        for name in compiled.invalid:
            damaged.add(compiled.geometry["results"][name]["source"]["handle"])
        if compiled.parameters:
            for name, reads in compiled.parameters["geometry_reads"].items():
                if compiled.invalid.keys() & set(reads):
                    parameters.add(name)
                    affected.update(compiled.parameters["affected_steps"][name])
    dependent, stopped = [], []
    for i, node in enumerate(graph):
        if i < completed:
            continue
        step_id = node["step_id"]
        inputs, writes = access[i]
        if compiled:
            inputs.update(compiled.handles(i))
        if (step_id == failed or step_id in affected or affected.intersection(node["depends_on"])
                or damaged.intersection(inputs)):
            inspect.update(inputs)
            damaged.update(writes)
            affected.add(step_id)
            if step_id != failed:
                dependent.append(step_id)
        else:
            stopped.append(step_id)
    inspect.update(damaged)
    unconfirmed = [failed] if failed and data.get("phase") != "prepare_step" else []
    manual = not (run and run.has_design_proof)
    return _report(failed, invalid, inspect, dependent, stopped, unconfirmed, parameters, manual)
