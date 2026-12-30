"""Verify a replan against a stopped design, without replaying any of its writes."""
from __future__ import annotations

import hmac
import json
import math
import re
import secrets

from .common import current_scope
from .plan_contract import valid_circle
from .run_history import RunConflict, _digest, _drawing_revision, recovery_proof
from .workflow import _delta, _fingerprint, _same

_SEAL_KEY = secrets.token_bytes(32)
_SNAPSHOT = ("workspace_id", "drawing_id", "scan_id", "layer", "fingerprint")


def _design_digest(plan):
    # Secrets are process-local. Compare the entire original design, including
    # all conditions, without requiring the old process or compact reference.
    source = {k: v for k, v in plan.items() if k not in ("review", "replan")}
    if "workflow_patch" in source:
        source["workflow_patch"] = {k: v for k, v in source["workflow_patch"].items() if k != "seal"}
    return _digest(source)


def design_proof(plan):
    """Keep bounded native measurements privately. No free-form args or COM output."""
    snapshot = plan.get("design_snapshot")
    bindings = plan.get("bindings")
    if (not isinstance(snapshot, dict) or snapshot.keys() != set(_SNAPSHOT)
            or not all(isinstance(v, str) and 0 < len(v) <= 256 for v in snapshot.values())
            or not re.fullmatch(r"design(?:_patch)?_[a-f0-9]{16}", str(plan.get("plan_id")))
            or not isinstance(bindings, dict) or not 1 <= len(bindings) <= 131
            or not all(isinstance(v, str) and re.fullmatch("[A-Za-z0-9]{1,32}", v) for v in bindings.values())
            or any(s.get("op") not in ("move_entity", "scale_entity") for s in plan["steps"])):
        return None
    handles = set(bindings.values())
    before = {}
    for check in plan.get("preconditions", []):
        target, value = check.get("target"), check.get("value")
        if check.get("type") != "circle" or not isinstance(target, str) or target not in handles:
            continue
        if (not valid_circle(value) or value.keys() != {"center", "layer", "radius", "normal"}
                or len(value["layer"]) > 255):
            return None
        before[target] = value
    if before.keys() != handles or len(before) != len(bindings):
        return None
    return json.dumps({"snapshot": {k: snapshot[k] for k in _SNAPSHOT}, "before": before,
                       "digest": _design_digest(plan)}, allow_nan=False)


def _seal(source, run_id, db):
    base = {k: v for k, v in source.items() if k not in ("review", "replan")}
    content = _digest([str(db.db_path), current_scope(db), _drawing_revision(db.get_context()), run_id, base])
    return hmac.digest(_SEAL_KEY, content.encode(), "sha256").hex()


def valid_replan(source, db):
    marker = source["replan"]
    try:
        return (isinstance(marker, dict) and marker.keys() == {"run_id", "seal"}
                and isinstance(marker["run_id"], str) and isinstance(marker["seal"], str) and marker["seal"].isascii()
                and hmac.compare_digest(marker["seal"], _seal(source, marker["run_id"], db)))
    except RunConflict:
        return False


def _verify_allowed(observed, before, original):
    # A move followed by a scale can also stop between those two operations.
    allowed = {handle: [circle] for handle, circle in before.items()}
    for step in original["steps"]:
        args = step["args"]
        states = allowed[args["handle"]]
        current = states[-1]
        if step["op"] == "move_entity":
            states.append({**current, "center": args["to_point"]})
        else:
            states.append({**current, "radius": current["radius"] * args["scale"]})
    for handle, states in allowed.items():
        actual = observed[handle]
        if (math.dist(actual["normal"], states[0]["normal"]) > 1e-8
                or not any(_same(actual, candidate) for candidate in states)):
            raise ValueError(f"Protected geometry changed outside the original steps on {handle}.")


def verify_goal(db, marker, model, features, observed, matched, snapshot, patch, binding_id):
    from .plan import _normalize_plan
    from .workflow_patch import patch_delta

    if (not isinstance(marker, dict) or marker.keys() != {"run_id", "stopped"} or marker["stopped"] is not True
            or not isinstance(marker["run_id"], str) or not re.fullmatch("[a-f0-9]{32}", marker["run_id"])):
        raise ValueError("Supply the original run_id and confirm stopped=true after checking the execution owner.")
    run_id = marker["run_id"]
    proof = recovery_proof(db, run_id, snapshot["scan_id"])
    old, before = proof["snapshot"], proof["before"]
    if (any(snapshot[k] != old[k] for k in ("workspace_id", "drawing_id", "layer"))
            or set(matched.values()) != before.keys()):
        raise ValueError("The drawing, design layer or bound handle set changed.")
    # Reconstruct the original layer, using live observations for all surplus
    # circles. The complete fingerprint catches additions, deletions and edits.
    previous = {**observed, **before}
    if old["fingerprint"] != _fingerprint(previous):
        raise ValueError("The original protected circle set or surplus geometry changed.")
    if patch is not None:
        original = patch_delta(model, patch, features, previous, matched, old, binding_id)
    else:
        original = _delta(model, features, previous, matched, old)
    plan = original["plan"]
    if not plan or _design_digest(_normalize_plan(plan)) != proof["digest"]:
        raise ValueError("Use the exact original specification, bindings and patch. The protected proposal differs.")
    _verify_allowed(observed, before, plan)
    return {"run_id": run_id, "scan_id": snapshot["scan_id"], "original_steps": len(plan["steps"]),
            "replay_allowed": False, "manual_review": False}


def attach_proposal(db, data, recovery):
    from .plan import _normalize_plan

    plan = data["plan"]
    data["recovery"] = {**recovery, "remaining_steps": data["step_count"]}
    if plan:
        run_id = recovery["run_id"]
        plan["replan"] = {"run_id": run_id, "seal": _seal(_normalize_plan(plan), run_id, db)}
