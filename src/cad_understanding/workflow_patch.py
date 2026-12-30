"""Field-specific circle edits against a complete, explicitly bound design."""
from __future__ import annotations

import hashlib
import hmac
from itertools import combinations
import json
import math
import secrets
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .common import stable_id
from .plan_contract import valid_circle
from .workflow import _TOL, _delta

_SEAL_KEY = secrets.token_bytes(32)


class Patch(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    update_fields: list[Literal["hole_diameter", "bore_diameter"]] = Field(min_length=1, max_length=2)
    on_external_change: Literal["block", "preserve"] = "block"
    confirmed_state: dict | None = None

    @model_validator(mode="after")
    def unique_fields(self):
        if len(set(self.update_fields)) != len(self.update_fields):
            raise ValueError("Each patch field may be selected only once.")
        if "confirmed_state" in self.model_fields_set and not self.confirmed_state:
            raise ValueError("Use a previous current_state, or omit confirmed_state.")
        return self


class PatchConflict(ValueError):
    def __init__(self, message, report):
        self.report = report
        super().__init__(message)


def _encode(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _digest(data):
    return hashlib.sha256(_encode(data)).hexdigest()


def target_id(model, patch: Patch, binding_id):
    request = patch.model_dump(exclude_none=True)
    request["update_fields"].sort()
    return _digest([model.model_dump(), request, binding_id])


def _seal(normalized):
    info = {k: v for k, v in normalized["workflow_patch"].items() if k != "seal"}
    return hmac.digest(_SEAL_KEY, _encode({**normalized, "workflow_patch": info}), "sha256").hex()


def valid_patch_plan(normalized):
    info = normalized.get("workflow_patch")
    if not isinstance(info, dict) or not isinstance(info.get("seal"), str) or not info["seal"].isascii():
        return False
    try:
        return hmac.compare_digest(info["seal"], _seal(normalized))
    except (TypeError, ValueError, RecursionError):
        return False


def _state(model, current, snapshot, matched, binding_id):
    structure = {k: v for k, v in model.model_dump().items() if k in ("kind", "count", "rows", "columns")}
    state = {k: snapshot[k] for k in ("workspace_id", "drawing_id", "scan_id", "layer")}
    state.update(structure=structure, bindings=matched, binding_id=binding_id, circles=current)
    return {**state, "fingerprint": _digest(state)}


def _confirmed(baseline, state):
    if baseline is None:
        return None
    if (baseline.keys() != state.keys()
            or any(baseline[k] != state[k] for k in ("workspace_id", "drawing_id", "layer", "bindings",
                                                       "binding_id", "structure"))
            or not isinstance(baseline["scan_id"], str) or not baseline["scan_id"]
            or not isinstance(baseline["circles"], dict) or baseline["circles"].keys() != state["circles"].keys()
            or baseline["fingerprint"] != _digest({k: v for k, v in baseline.items() if k != "fingerprint"})):
        raise ValueError("The confirmed state does not match this drawing, structure and binding map.")
    for circle in baseline["circles"].values():
        if (not valid_circle(circle) or set(circle) != {"center", "layer", "normal", "radius"}
                or len(circle["center"]) != 3 or abs(circle["center"][2]) > _TOL
                or math.hypot(*circle["normal"][:2]) > 1e-8 or circle["layer"].casefold() != state["layer"].casefold()):
            raise ValueError("Invalid confirmed geometry.")
    return baseline["circles"]


def _layout(circles, surplus, selected):
    """Check the proposed actual layout, including centers retained by preserve."""
    holes = [c for name, c in circles.items() if name.startswith("hole_")]
    for a, b in combinations(holes, 2):
        if math.dist(a["center"], b["center"]) <= a["radius"] + b["radius"] + _TOL:
            raise ValueError("The measured hole positions would touch or overlap.")
    if "rim" in circles:
        rim = circles["rim"]
        rings = [circles[k] for k in ("bore", "hub", "rim") if k in circles]
        if any(math.dist(rim["center"], c["center"]) > _TOL for c in rings):
            raise ValueError("The measured bore, hub and rim must be concentric.")
        if any(a["radius"] + _TOL >= b["radius"] for a, b in zip(rings, rings[1:])):
            raise ValueError("The measured bore, hub and rim must be strictly nested.")
        for hole in holes:
            pitch = math.dist(rim["center"], hole["center"])
            if (pitch - hole["radius"] <= rings[-2]["radius"] + _TOL
                    or pitch + hole["radius"] >= rim["radius"] - _TOL):
                raise ValueError("A measured hole would intersect the rim, bore or hub.")
    for other in surplus.values():
        for name in selected:
            changed = circles[name]
            d = math.dist(other["center"], changed["center"])
            r, s = other["radius"], changed["radius"]
            if abs(r-s) - _TOL <= d <= r+s + _TOL:
                raise ValueError("An unbound circle touches or intersects a selected feature.")


def patch_delta(model, patch, features, observed, matched, snapshot, binding_id):
    from .plan import _normalize_plan

    options = Patch.model_validate(patch)
    fields = sorted(options.update_fields)
    selectors = {"hole_diameter": [name for name in features if name.startswith("hole_")],
                 "bore_diameter": ["bore"] if "bore" in features else []}
    if any(not selectors[field] for field in fields):
        raise ValueError("The selected diameter is not present in this design.")
    selected = {name: field for field in fields for name in selectors[field]}
    current = {name: observed[matched[name]] for name in features}
    state = _state(model, current, snapshot, matched, binding_id)
    confirmed = _confirmed(options.confirmed_state, state)
    proposed = {k: dict(value) for k, value in current.items()}
    differences, conflicts = [], []
    for name, desired in features.items():
        actual = current[name]
        previous = confirmed[name] if confirmed else None
        for field in ("center", "radius", "normal"):
            if field == "radius" and name in selected:
                proposed[name]["radius"] = desired["radius"]
                if (previous and abs(actual["radius"] - previous["radius"]) > _TOL
                        and abs(actual["radius"] - desired["radius"]) > _TOL):
                    conflicts.append({"feature": name, "field": selected[name], "confirmed": 2*previous["radius"],
                                      "current": 2*actual["radius"], "requested": 2*desired["radius"]})
                continue
            expected = desired[field]
            if field == "normal":
                expected = previous[field] if previous else actual[field]
            delta = abs(actual[field] - expected) if field == "radius" else math.dist(actual[field], expected)
            if delta > (1e-8 if field == "normal" else _TOL):
                differences.append({"feature": name, "field": field, "current": actual[field], "requested": expected})
    if options.on_external_change == "block":
        conflicts.extend(differences)
    report = {"update_fields": fields, "on_external_change": options.on_external_change,
              "selected": list(selected), "preserved": [name for name in features if name not in selected],
              "differences": differences, "conflicts": conflicts, "target_id": target_id(model, options, binding_id)}
    if conflicts:
        raise PatchConflict("Check the field conflicts. No geometry was changed.", report)
    surplus = {h: observed[h] for h in sorted(observed.keys() - set(matched.values()))}
    _layout(proposed, surplus, selected)
    data = _delta(model, proposed, observed, matched, snapshot)
    data["patch"] = {**report, "current_state": state}
    if batch := data["plan"]:
        for handle, value in surplus.items():
            guard = {"type": "circle", "target": handle, "value": value}
            batch["preconditions"].append(guard)
            batch["postconditions"].append(guard)
            batch["preserve"].append({"target": handle, "properties": ["circle"]})
        batch["description"] = f"Update only {', '.join(fields)} on {model.layer}"
        batch["plan_id"] = stable_id("design_patch", report["target_id"], snapshot)
        batch["workflow_patch"] = dict(report)
        batch["workflow_patch"]["seal"] = _seal(_normalize_plan(batch))
    return data
