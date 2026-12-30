"""Compile desired features into a reviewed delta against one version of a drawing.

Coordinates are absolute model-space XY. Native handles are never inferred from
nearest-neighbour distance. Only an exact observation or caller-supplied binding
can identify an existing feature. Surplus geometry is never deleted.
"""

from __future__ import annotations

import hashlib
import json
import math
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from src.cad_database import CADDatabase
from .common import decode_json, get_db, stable_id
from .plan_contract import valid_circle
from .result import ToolResult, error_result, ok_result

Positive = Annotated[float, Field(gt=0)]
_TOL = 1e-6
_MAX_HOLES = 128


class _Layout(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False, str_strip_whitespace=True)
    center: list[float] = Field(min_length=2, max_length=2, description="World XY at the center of the layout.")
    layer: str = Field(min_length=1, max_length=255, description="Visible drawing layer containing the features.")

    def circle(self, radius: float, u: float = 0, v: float = 0) -> dict:
        x, y = self.center
        result = {"center": [x + u, y + v, 0.0], "radius": radius, "layer": self.layer, "normal": [0.0, 0.0, 1.0]}
        if max(math.ulp(value) for value in (*self.center, *result["center"], radius)) > _TOL:
            raise ValueError("Coordinates are too large to verify at the required precision.")
        if not valid_circle(result) or radius <= _TOL:
            raise ValueError("A derived circle is nonfinite or below the verification tolerance.")
        return result


class Ring(_Layout):
    kind: Literal["ring"]
    outer_diameter: Positive
    bore_diameter: Positive

    def features(self) -> dict:
        if self.outer_diameter <= self.bore_diameter + 2 * _TOL:
            raise ValueError("The outside diameter must exceed the bore diameter.")
        return {"rim": self.circle(self.outer_diameter / 2), "bore": self.circle(self.bore_diameter / 2)}


class BoltCircle(_Layout):
    kind: Literal["bolt_circle"]
    pitch_diameter: Positive = Field(description="Diameter through the hole centers.")
    hole_diameter: Positive
    count: int = Field(ge=2, le=_MAX_HOLES)
    start_angle: float = Field(0, description="First center in degrees counterclockwise from +X.")

    def features(self) -> dict:
        chord = self.pitch_diameter * math.sin(math.pi / self.count)
        if chord <= self.hole_diameter + _TOL:
            raise ValueError("Neighboring holes would touch or overlap. Increase the pitch or reduce the hole size.")
        features = {}
        for i in range(self.count):
            angle = math.radians(self.start_angle % 360 + i * 360.0 / self.count)
            pitch = self.pitch_diameter / 2
            features[f"hole_{i + 1:03d}"] = self.circle(
                self.hole_diameter / 2, pitch * math.cos(angle), pitch * math.sin(angle)
            )
        return features


class Flange(BoltCircle):
    kind: Literal["flange"]
    outer_diameter: Positive
    bore_diameter: Positive
    hub_diameter: Positive | None = None

    def features(self) -> dict:
        inner = self.hub_diameter or self.bore_diameter
        if self.hub_diameter is not None and self.hub_diameter <= self.bore_diameter + 2 * _TOL:
            raise ValueError("The hub must be larger than the bore.")
        if self.pitch_diameter - self.hole_diameter <= inner + 2 * _TOL:
            raise ValueError("Holes would touch the hub or bore. Increase the pitch diameter.")
        if self.pitch_diameter + self.hole_diameter >= self.outer_diameter - 2 * _TOL:
            raise ValueError("Holes would reach the outer edge. Increase the outside diameter.")
        features = {"rim": self.circle(self.outer_diameter / 2), "bore": self.circle(self.bore_diameter / 2)}
        if self.hub_diameter is not None:
            features["hub"] = self.circle(self.hub_diameter / 2)
        return {**features, **super().features()}


class HoleGrid(_Layout):
    kind: Literal["hole_grid"]
    rows: int = Field(ge=1, le=_MAX_HOLES)
    columns: int = Field(ge=1, le=_MAX_HOLES)
    row_spacing: Positive
    column_spacing: Positive
    hole_diameter: Positive
    rotation: float = Field(0, description="Counterclockwise rotation in degrees about the grid center.")

    @model_validator(mode="after")
    def check_spacing(self):
        if not 2 <= self.rows * self.columns <= _MAX_HOLES:
            raise ValueError(f"Provide between 2 and {_MAX_HOLES} holes.")
        if (
            self.rows > 1
            and self.row_spacing <= self.hole_diameter + _TOL
            or self.columns > 1
            and self.column_spacing <= self.hole_diameter + _TOL
        ):
            raise ValueError("Spacing must exceed the hole diameter.")
        return self

    def features(self) -> dict:
        features = {}
        angle = math.radians(self.rotation % 360)
        c, s = math.cos(angle), math.sin(angle)
        for row in range(self.rows):
            for col in range(self.columns):
                x = (col - (self.columns - 1) / 2) * self.column_spacing
                y = (row - (self.rows - 1) / 2) * self.row_spacing
                features[f"hole_{row + 1:03d}_{col + 1:03d}"] = self.circle(
                    self.hole_diameter / 2, c * x - s * y, s * x + c * y
                )
        return features


DesignSpec = Annotated[Ring | BoltCircle | Flange | HoleGrid, Field(discriminator="kind")]
_SPEC = TypeAdapter(DesignSpec)


def _fingerprint(circles: dict, *, legacy=False) -> str:
    # Native scans return floats. Older SQLite caches can contain integer normal
    # components. Normalize representation only, never round geometry to fit.
    if not legacy:
        circles = {h: {**c, "normal": [float(v) for v in c["normal"]]} for h, c in circles.items()}
    return hashlib.sha256(json.dumps(circles, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _observations(db: CADDatabase, layer: str) -> tuple[dict, dict]:
    where, params = db._entity_scope_clause()
    with db._conn() as conn:
        conn.execute("BEGIN")
        state = db._read_scan_state(conn)
        if not state.get("complete") or state.get("stale"):
            raise ValueError("A complete replacement scan is required for reconciliation.")
        rows = conn.execute(
            f"SELECT native_handle,layer,geometry FROM cad_entities WHERE {where} "
            "AND layer=? COLLATE NOCASE AND type IN ('AcDbCircle','Circle') ORDER BY native_handle",
            (*params, layer),
        )
        observed = {}
        for row in rows:
            geometry = decode_json(row["geometry"])
            if not isinstance(geometry, dict):
                raise ValueError("Invalid cached geometry. Rescan with standard detail.")
            circle = {
                "center": geometry.get("center"),
                "radius": geometry.get("radius"),
                "normal": geometry.get("normal"),
                "layer": row["layer"],
            }
            if not valid_circle(circle):
                raise ValueError(
                    f"Missing native circle geometry on {row['native_handle']}. Scan with standard detail."
                )
            circle["center"] = [float(v) for v in circle["center"]]
            if len(circle["center"]) == 2:
                circle["center"].append(0.0)
            circle["radius"] = float(circle["radius"])
            if math.hypot(*circle["normal"][:2]) > 1e-8 or abs(circle["center"][2]) > _TOL:
                raise ValueError(
                    f"Circle {row['native_handle']} is outside the world XY plane. Use a dedicated planar layer."
                )
            key = row["native_handle"].upper()
            if key in observed:
                raise ValueError("The scan has conflicting circle handles. Rescan before editing.")
            observed[key] = circle
    digest = _fingerprint(observed)
    snapshot = {
        "workspace_id": params[0],
        "drawing_id": params[1],
        "scan_id": state["scan_id"],
        "layer": layer,
        "fingerprint": digest,
    }
    return observed, snapshot


def check_design_snapshot(expected: dict, *, fresh: bool, database: CADDatabase | None = None) -> None:
    """Check the compile revision, then independently compare a fresh native scan before dispatch."""
    from src.cad_tools import query_tools

    observed, current = _observations(database if database is not None else query_tools.db, expected["layer"])
    if (any(current[key] != expected[key] for key in ("workspace_id", "drawing_id"))
            or not fresh and current["scan_id"] != expected["scan_id"]
            or current["fingerprint"] != expected["fingerprint"] and _fingerprint(observed, legacy=True) != expected["fingerprint"]):
        raise ValueError("The target drawing, scan or observed geometry changed. Recompile the design.")


def _same(first: dict, second: dict) -> bool:
    return (
        math.dist(first["center"], second["center"]) <= _TOL
        and abs(first["radius"] - second["radius"]) <= _TOL
        and first["layer"].casefold() == second["layer"].casefold()
    )


def feature_binding_id(db: CADDatabase, handles: dict[str, str]) -> str | None:
    """Identify a feature map within one workspace and drawing, independently of scan revision."""
    if not handles:
        return None
    ctx = db.get_context()
    items = sorted((name, handle.strip().upper()) for name, handle in handles.items())
    return stable_id("bindings", ctx.workspace_id, ctx.drawing_id, json.dumps(items))


def _match(features: dict, observed: dict, bindings: dict) -> dict:
    matched = {}
    for name, handle in bindings.items():
        if name not in features:
            raise ValueError(f"Feature {name} was removed. Review surplus geometry explicitly before proceeding.")
        if not isinstance(handle, str) or handle.strip().upper() not in observed:
            raise ValueError(f"Binding for {name} is not a circle on the requested layer.")
        matched[name] = handle.strip().upper()
    used = set(matched.values())
    if len(used) != len(matched):
        raise ValueError("Two features cannot claim the same handle.")
    for name, target in features.items():
        if name in matched:
            continue
        candidates = [h for h, c in observed.items() if h not in used and _same(c, target)]
        if len(candidates) > 1:
            raise ValueError(f"Ambiguous feature {name}. Inspect the coincident geometry and provide bindings.")
        if candidates:
            matched[name] = candidates[0]
            used.add(candidates[0])
    unused = observed.keys() - used
    for name, handle in matched.items():
        if not _same(observed[handle], features[name]) and any(_same(observed[h], features[name]) for h in unused):
            raise ValueError(f"An unbound circle already occupies the target for {name}. Inspect it before editing.")
    if len(matched) < len(features) and unused:
        raise ValueError(
            "Unmatched circles remain on this layer. Supply explicit feature bindings or choose a dedicated layer."
        )
    return matched


def _delta(spec: _Layout, features: dict, observed: dict, matched: dict, snapshot: dict | None) -> dict:
    steps, before, after = [], [], []
    refs = {}
    changes = {"create": [], "update": [], "keep": []}
    for name, desired in features.items():
        ref = matched.get(name)
        x, y, _ = desired["center"]
        if not ref:
            ref = "$" + name
            steps.append(
                {
                    "step_id": f"create_{name}",
                    "op": "draw_circle",
                    "save_as": ref,
                    "args": {"center_x": x, "center_y": y, "radius": desired["radius"], "layer": spec.layer},
                }
            )
            changes["create"].append(name)
        else:
            current = observed[ref]
            desired = {**desired, "normal": current["normal"]}
            before.append({"type": "circle", "target": ref, "value": current})
            if _same(current, desired):
                changes["keep"].append(name)
            else:
                changes["update"].append(name)
                dependencies = []
                if math.dist(current["center"], desired["center"]) > _TOL:
                    steps.append(
                        {
                            "step_id": f"move_{name}",
                            "op": "move_entity",
                            "args": {"handle": ref, "from_point": current["center"], "to_point": desired["center"]},
                        }
                    )
                    dependencies = [f"move_{name}"]
                if abs(current["radius"] - desired["radius"]) > _TOL:
                    steps.append(
                        {
                            "step_id": f"scale_{name}",
                            "op": "scale_entity",
                            "depends_on": dependencies,
                            "args": {
                                "handle": ref,
                                "base_point": desired["center"] if dependencies else current["center"],
                                "scale": desired["radius"] / current["radius"],
                            },
                        }
                    )
        refs[name] = ref
        after.append({"type": "circle", "target": ref, "value": desired})
    return {
        "status": "changes_required" if steps else "satisfied",
        "bindings": matched,
        "changes": changes,
        "step_count": len(steps),
        "plan": {
            "plan_id": stable_id("design", spec.model_dump_json(), snapshot),
            "description": f"Reconcile {spec.kind} on layer {spec.layer}",
            "design_snapshot": snapshot,
            "preconditions": before,
            "postconditions": after,
            "preserve": [{"target": matched[name], "properties": ["circle"]} for name in changes["keep"]],
            "bindings": refs,
            "requires_confirmation": True,
            "steps": steps,
        }
        if steps
        else None,
    }


def compile_cad_workflow(
    spec: DesignSpec | dict,
    bindings: dict[str, str] | None = None,
    mode: Literal["reconcile", "create"] = "reconcile",
    database: CADDatabase | None = None,
    *,
    binding_id: str | None = None,
    patch: dict | None = None,
    replan_from: dict | None = None,
) -> ToolResult:
    """Return the proposed difference, never dispatch a native operation."""
    from .plan import validate_cad_plan
    from .workflow_patch import PatchConflict, patch_delta
    from .workflow_recovery import attach_proposal, verify_goal

    blocked = {"status": "blocked"}
    if replan_from is not None:
        blocked["recovery"] = {"replay_allowed": False, "manual_review": True}
    try:
        model = _SPEC.validate_python(spec)
        features = model.features()
        if bindings is not None and (
            not isinstance(bindings, dict)
            or any(not isinstance(k, str) or not isinstance(v, str) for k, v in bindings.items())
        ):
            raise ValueError("Feature bindings must map feature names to handle strings.")
        if binding_id is not None and not bindings:
            raise ValueError("Provide the original bindings with their binding_id.")
        if mode not in ("create", "reconcile") or (mode == "create" and bindings):
            raise ValueError("Use reconcile to edit existing bindings, or create for an explicitly new design.")
        if (patch is not None or replan_from is not None) and (
                mode != "reconcile" or not binding_id or not bindings or bindings.keys() != features.keys()):
            raise ValueError("A patch or replan requires reconcile, the complete original bindings and binding_id.")
        db = get_db(database) if mode == "reconcile" else None
        observed, snapshot = _observations(db, model.layer) if db is not None else ({}, None)
        if binding_id is not None and binding_id != feature_binding_id(db, bindings):
            raise ValueError(
                "Bindings belong to a different drawing or feature map. Reconcile the original design first."
            )
        matched = _match(features, observed, bindings or {})
        if binding_id is None and any(not _same(observed[handle], features[name]) for name, handle in matched.items()):
            raise ValueError("Editing existing geometry needs binding_id and bindings from the original design.")
        if replan_from is not None:
            recovery = verify_goal(db, replan_from, model, features, observed, matched, snapshot, patch, binding_id)
        if patch is not None:
            data = patch_delta(model, patch, features, observed, matched, snapshot, binding_id)
        else:
            data = _delta(model, features, observed, matched, snapshot)
        data["binding_id"] = feature_binding_id(db, matched) if matched else None
    except PatchConflict as exc:
        return error_result(str(exc), data={**blocked, "patch": exc.report},
                            next_tools=["scan_all_entities", "compile_cad_workflow"])
    except ValidationError as exc:
        return error_result(
            "Invalid workflow parameters.",
            data={**(blocked if replan_from is not None else {}),
                  "errors": exc.errors(include_url=False, include_context=False, include_input=False)},
        )
    except (ValueError, OverflowError) as exc:
        return error_result(str(exc), data=blocked, next_tools=["scan_all_entities", "build_drawing_ir"])
    data.update(spec=model.model_dump(), mode=mode, feature_count=len(features), tolerance=_TOL)
    if replan_from is not None:
        attach_proposal(db, data, recovery)
    if not data["plan"]:
        return ok_result(
            ("The selected diameters already match. No writes are needed." if patch is not None
             else "Every feature already matches the scan. No writes are needed."),
            data=data,
            handles=list(matched.values()),
            next_tools=["validate_geometry"],
        )
    validation = validate_cad_plan({k: v for k, v in data["plan"].items() if k != "replan"})
    if not validation["ok"]:
        return validation
    return ok_result(
        f"Prepared {data['step_count']} steps for {len(features)} features. Review and dry-run the plan.",
        data=data,
        handles=list(matched.values()),
        warnings=["Create mode ignores the cache. Use it only in an empty target area."] if mode == "create" else [],
        next_tools=["validate_cad_plan", "dry_run_cad_plan"],
    )
